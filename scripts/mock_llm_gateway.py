"""压测与故障演练专用的真实工具协议假模型网关（OpenAI /v1/chat/completions 兼容）。

为什么要写这个状态机假网关，而不是在压测里直接 mock 掉整个 worker：
  如果把 worker 换成“睡 1 秒直接写 completed”，压测就完全测不到真正的系统瓶颈与状态机：
  混合检索、原文行级读取、cite 引文唯一性与数字截断校验、write_note 上下文压缩、
  compose 引用编号与未核实数字校验、Redis 跨进程并发信号量抢牌、PG 断点落库与 SSE 实时增量转发。
  这个假网关不跳过任何一行生产代码——它根据请求里的 messages 历史推进真实的五步工具链：
      understand -> search_docs -> read_section -> cite -> write_note -> finalize -> compose
  同时提供 /__admin/faults 控制接口（仅绑回环/压测内网），可按题目标记、模型、阶段、剩余次数或概率
  精确注入 429 Retry-After、502、流式缺 [DONE] EOF、流式半途断连，确定性验证 L1~L5 五层防线。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger("mock_llm_gateway")

NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
FAULT_TAG_RE = re.compile(r"\[FAULT:[^\]]+\]\s*")


@dataclass
class FaultRule:
    """一条故障注入规则：所有非空过滤条件同时满足时触发。"""

    rule_id: str
    action: str  # http_429 / http_502 / incomplete_stream_eof / midstream_drop / slow_ms
    question_substring: str | None = None
    model: str | None = None
    purpose: str | None = None  # understand / harness / compose
    harness_step: int | None = None
    retry_after: str = "1"
    delay_ms: int = 0
    remaining: int | None = None  # None = 持续生效直到 reset；正整数 = 触发对应次数后自动失效
    probability: float = 1.0


class GatewayState:
    """线程安全的故障规则表与调用统计计数器。"""

    def __init__(self, step_delay_ms: int = 0) -> None:
        self._lock = threading.Lock()
        self.step_delay_ms = step_delay_ms
        self._rules: list[FaultRule] = []
        self._calls: dict[str, int] = {}
        self._fault_hits: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._rules.clear()
            self._calls.clear()
            self._fault_hits.clear()

    def set_rules(self, raw_rules: list[dict[str, Any]], *, append: bool = False) -> int:
        parsed = [FaultRule(**item) for item in raw_rules]
        with self._lock:
            if not append:
                self._rules.clear()
            self._rules.extend(parsed)
            return len(self._rules)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "step_delay_ms": self.step_delay_ms,
                "rules": [asdict(r) for r in self._rules],
                "calls": dict(self._calls),
                "fault_hits": dict(self._fault_hits),
            }

    def match_fault(
        self,
        *,
        model: str,
        purpose: str,
        question: str,
        harness_step: int | None,
    ) -> FaultRule | None:
        with self._lock:
            key = f"{model}:{purpose}"
            self._calls[key] = self._calls.get(key, 0) + 1
            for rule in self._rules:
                if rule.remaining is not None and rule.remaining <= 0:
                    continue
                if rule.model is not None and rule.model != model:
                    continue
                if rule.purpose is not None and rule.purpose != purpose:
                    continue
                if (
                    rule.question_substring is not None
                    and rule.question_substring not in question
                ):
                    continue
                if rule.harness_step is not None and rule.harness_step != harness_step:
                    continue
                if rule.probability < 1.0 and random.random() >= rule.probability:
                    continue
                if rule.remaining is not None:
                    rule.remaining -= 1
                self._fault_hits[rule.rule_id] = self._fault_hits.get(rule.rule_id, 0) + 1
                return FaultRule(**asdict(rule))
        return None


def _alnum_count(text: str) -> int:
    return sum(1 for ch in text if ch.isalnum())


def _clean_question(raw_question: str) -> str:
    """剥掉压测用于定向触发故障的 [FAULT:...] 标签，保留干净的检索词。"""
    cleaned = FAULT_TAG_RE.sub("", raw_question).strip()
    first_line = cleaned.splitlines()[0].strip() if cleaned else ""
    return (first_line or "营业收入")[:80]


def _extract_question(messages: list[dict[str, Any]]) -> str:
    for msg in messages:
        if msg.get("role") == "user":
            content = str(msg.get("content") or "")
            if not content.startswith("工作笔记 revision="):
                return content
    return ""


def _infer_harness_step(messages: list[dict[str, Any]]) -> int:
    """推断当前处于 Harness 第几步（兼容 write_note 压缩后的上下文）。"""
    if len(messages) <= 2:
        return 0
    last = messages[-1]
    if last.get("role") == "user" and str(last.get("content") or "").startswith(
        "工作笔记 revision="
    ):
        return 4
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    if any(
        m.get("role") == "user"
        and str(m.get("content") or "").startswith("工作笔记 revision=")
        for m in messages
    ):
        return 4 + len(tool_msgs)
    return len(tool_msgs)


def _pick_unique_quote(block_text: str, skip_quotes: set[str] | None = None) -> str:
    """从原文中挑选一段 >= 6 有效字符、整行边界（不切断数字）且在块内唯一的引文。"""
    excluded = skip_quotes or set()
    lines = [ln.strip() for ln in block_text.splitlines() if ln.strip()]
    candidates: list[tuple[int, str]] = []

    # 优先选相邻两行组合：在财务表格里单行可能重复，两行组合唯一率极高且严格落在行边界上
    for idx in range(len(lines) - 1):
        span = f"{lines[idx]}\n{lines[idx + 1]}"
        alnum = _alnum_count(span)
        if 10 <= alnum <= 240 and len(span) <= 320 and span not in excluded:
            if block_text.count(span) == 1:
                has_digit = 1 if any(c.isdigit() for c in span) else 0
                candidates.append((has_digit * 1000 + alnum, span))

    for ln in lines:
        alnum = _alnum_count(ln)
        if 6 <= alnum <= 240 and len(ln) <= 320 and ln not in excluded:
            if block_text.count(ln) == 1:
                has_digit = 1 if any(c.isdigit() for c in ln) else 0
                candidates.append((has_digit * 500 + alnum, ln))
        elif len(ln) > 320:
            # 超长自然段按句号/分号切分，句末同样不会切断数字
            for sent in re.split(r"(?<=[。；])", ln):
                sent = sent.strip()
                s_alnum = _alnum_count(sent)
                if 8 <= s_alnum <= 220 and sent not in excluded and block_text.count(sent) == 1:
                    has_digit = 1 if any(c.isdigit() for c in sent) else 0
                    candidates.append((has_digit * 400 + s_alnum, sent))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    fallback = block_text.strip()[:160]
    return fallback if _alnum_count(fallback) >= 6 else "原文披露数据核实无误"


def _find_last_read_section(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    for msg in reversed(messages):
        if msg.get("role") == "tool" and msg.get("name") == "read_section":
            payload = json.loads(str(msg.get("content") or "{}"))
            if payload.get("ok") and isinstance(payload.get("data"), dict):
                return payload["data"]
    return None


def _plan_harness_action(messages: list[dict[str, Any]]) -> tuple[str, str, dict[str, Any]]:
    """根据当前 messages 状态返回 (思考文本, 工具名, 工具参数字典)。"""
    question = _clean_question(_extract_question(messages))
    if len(messages) <= 2:
        return (
            f"先在全库检索与“{question[:24]}”最相关的披露文档。",
            "search_docs",
            {"query": question, "top_k": 5},
        )

    last = messages[-1]
    last_role = last.get("role")
    last_content = str(last.get("content") or "")

    # write_note 成功后，loop.py 已将历史压缩成 [system, user_question, 工作笔记]
    if last_role == "user" and last_content.startswith("工作笔记 revision="):
        match = re.search(r"提取结论：(.+)", last_content)
        conclusion = (match.group(1).strip() if match else last_content.splitlines()[-1])[:180]
        return (
            "工作笔记已整理完毕，核对引文无误，提交最终答案。",
            "finalize",
            {"answers": [conclusion or "详见引用原文"]},
        )

    if last_role == "tool":
        tool_name = str(last.get("name") or "")
        result = json.loads(last_content or "{}")
        ok = bool(result.get("ok"))
        data = result.get("data") or {}
        err = str(result.get("error") or "")

        if tool_name == "search_docs":
            rows = data.get("results") or []
            for row in rows:
                if row.get("doc_id") and row.get("best_block_id"):
                    return (
                        f"命中文档 {row['doc_id']}，读取最佳段落 {row['best_block_id']} 核实原文。",
                        "read_section",
                        {
                            "doc_id": row["doc_id"],
                            "block_id": row["best_block_id"],
                            "row_offset": 0,
                            "max_chars": 3000,
                        },
                    )
            return (
                "语料库未检索到匹配段落，按规范放弃作答。",
                "escalate",
                {"reason_code": "no_evidence", "detail": "未检索到相关披露段落"},
            )

        if tool_name == "read_section" and ok:
            doc_id = str(data["doc_id"])
            block_id = str(data["block_id"])
            quote = _pick_unique_quote(str(data.get("text") or ""))
            return (
                f"已读完 {block_id} 原文，锁定关键披露句并登记原文引用。",
                "cite",
                {"doc_id": doc_id, "block_id": block_id, "quote": quote},
            )

        if tool_name == "cite":
            if ok:
                matched = str(data.get("matched_text") or data.get("quote") or "").strip()
                one_line = re.sub(r"\s+", " ", matched)[:140]
                note = (
                    f"核心证据（{data.get('doc_id')}/{data.get('block_id')}）：{one_line}\n"
                    f"提取结论：{one_line}"
                )
                return (
                    "原文引用校验通过，写入工作笔记压缩上下文。",
                    "write_note",
                    {"note": note},
                )
            # 若首次选的引文恰好在未读尾部重复（quote_ambiguous），换一条引文再试一次，不死循环
            prev_read = _find_last_read_section(messages)
            prior_cites = sum(
                1 for m in messages if m.get("role") == "tool" and m.get("name") == "cite"
            )
            if prev_read is not None and prior_cites < 2:
                tried = str((result.get("detail") or {}).get("raw_quote") or "")
                alt_quote = _pick_unique_quote(str(prev_read.get("text") or ""), {tried})
                return (
                    "调整引文范围以确保在整段内唯一。",
                    "cite",
                    {
                        "doc_id": prev_read["doc_id"],
                        "block_id": prev_read["block_id"],
                        "quote": alt_quote,
                    },
                )
            fallback_text = re.sub(
                r"\s+", " ", str((prev_read or {}).get("text") or "核实完毕")
            )[:120]
            return (
                "记录当前已读要点进工作笔记。",
                "write_note",
                {"note": f"已读摘要：{fallback_text}\n提取结论：{fallback_text}"},
            )

        if tool_name == "finalize" and not ok:
            if err == "answer_format_invalid":
                # 调用方显式指定了 num / pct / tf 等严格格式时，从上下文提取匹配格式的短值修正提交
                joined = " ".join(str(m.get("content") or "") for m in messages)
                nums = NUMBER_RE.findall(joined)
                val = nums[-1] if nums else "1"
                return ("按题目要求的数值格式规范化后重新提交。", "finalize", {"answers": [val]})
            if err == "citation_required":
                return ("无可用引文时二次确认提交。", "finalize", {"answers": ["详见披露摘要"]})

    return (
        "证据链核对完成，提交结论。",
        "finalize",
        {"answers": [f"{question[:30]}核实完成"]},
    )


def _build_understand_json(messages: list[dict[str, Any]]) -> str:
    raw_user = str(messages[-1].get("content") or "")
    q = _clean_question(raw_user)
    title = q[:22] or "财务数据核查"
    return json.dumps(
        {
            "title": title,
            "label": f"{title[:16]} · 披露核实",
            "answer_format": "text",
        },
        ensure_ascii=False,
    )


def _build_compose_text(messages: list[dict[str, Any]]) -> str:
    """从 compose 提示词 `[1] ...【匹配原文】...` 提取真实引文，确保含真实数字且零未核实数字。"""
    prompt_body = str(messages[-1].get("content") or "")
    m = re.search(r"\[1\][^\n]*?【([^】]+)】", prompt_body, re.DOTALL)
    if m:
        snippet = re.sub(r"\s+", " ", m.group(1)).strip()[:120]
        return f"根据检索到的披露原文核实：{snippet} [1]。"
    if "[1]" in prompt_body:
        return "根据检索到的披露原文核实，相关事项与依据如引文所示 [1]。"
    return "根据检索到的披露材料整理结论如上。"


def create_server(
    host: str = "127.0.0.1",
    port: int = 8090,
    *,
    step_delay_ms: int = 0,
) -> tuple[ThreadingHTTPServer, GatewayState]:
    state = GatewayState(step_delay_ms=step_delay_ms)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug(fmt, *args)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _write_chunk(self, data: bytes) -> bool:
            try:
                self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError):
                # 客户端中途主动断流（例如用户点击“停止”取消执行）属预期行为，静默关连接不刷堆栈
                self.close_connection = True
                return False

        def _finish_chunked(self) -> None:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if self.path == "/__admin/state":
                self._send_json(200, state.snapshot())
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if self.path == "/__admin/reset":
                state.reset()
                self._send_json(200, {"ok": True})
                return
            if self.path == "/__admin/faults":
                payload = self._read_json()
                rules = payload.get("rules") or []
                count = state.set_rules(rules, append=bool(payload.get("append", False)))
                self._send_json(200, {"ok": True, "active_rules": count})
                return
            if self.path.rstrip("/").endswith("/chat/completions"):
                self._handle_chat_completions()
                return
            self._send_json(404, {"error": "not_found"})

        def _handle_chat_completions(self) -> None:
            body = self._read_json()
            model = str(body.get("model") or "DeepSeek")
            messages = body.get("messages") or []
            # 写回答也带着工具说明，要看最后一条是不是写作要求（prompts/answer.txt）
            writing = str(messages[-1].get("content") or "").startswith("资料查完了")
            has_tools = bool(body.get("tools")) and not writing
            is_stream = bool(body.get("stream"))
            purpose = "harness" if has_tools else ("compose" if is_stream else "understand")
            harness_step = _infer_harness_step(messages) if purpose == "harness" else None
            question = _extract_question(messages)

            fault = state.match_fault(
                model=model,
                purpose=purpose,
                question=question,
                harness_step=harness_step,
            )
            if fault is not None:
                if fault.delay_ms > 0:
                    time.sleep(fault.delay_ms / 1000.0)
                if fault.action == "http_429":
                    self._send_json(
                        429,
                        {"error": {"message": "rate limit injected", "type": "rate_limit"}},
                        extra_headers={"Retry-After": fault.retry_after},
                    )
                    return
                if fault.action == "http_502":
                    self._send_json(
                        502,
                        {"error": {"message": "upstream bad gateway injected"}},
                    )
                    return
                if fault.action in ("incomplete_stream_eof", "midstream_drop"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    partial = {
                        "id": "chatcmpl-fault",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"reasoning_content": "读取披露段落（半截断流演练）…"},
                                "finish_reason": None,
                            }
                        ],
                    }
                    self._write_chunk(
                        f"data: {json.dumps(partial, ensure_ascii=False)}\n\n".encode()
                    )
                    if fault.action == "incomplete_stream_eof":
                        # 正常结束分块流，但故意不发 data: [DONE] -> 触发 LLMIncompleteStream (L2)
                        self._finish_chunked()
                    else:
                        # 不发 0\r\n\r\n 终止块直接掐断 TCP 连接 -> 触发 RemoteProtocolError (L2)
                        self.close_connection = True
                    return

            delay_sec = state.step_delay_ms / 1000.0
            if purpose == "understand":
                if delay_sec > 0:
                    time.sleep(delay_sec)
                content = _build_understand_json(messages)
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-understand",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "reasoning_content": "提取题干主体与目标指标。",
                                    "content": content,
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 180, "completion_tokens": 42},
                    },
                )
                return

            if purpose == "harness":
                reasoning, tool_name, tool_args = _plan_harness_action(messages)
                step_idx = harness_step or 0
                call_id = f"call_mock_{step_idx}"
                args_json = json.dumps(tool_args, ensure_ascii=False)
                if not is_stream:
                    self._send_json(
                        200,
                        {
                            "id": f"chatcmpl-h-{step_idx}",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "reasoning_content": reasoning,
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": call_id,
                                                "type": "function",
                                                "function": {
                                                    "name": tool_name,
                                                    "arguments": args_json,
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 600 + step_idx * 150,
                                "completion_tokens": 65,
                            },
                        },
                    )
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                frames = [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": ""},
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"reasoning_content": reasoning},
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": call_id,
                                            "type": "function",
                                            "function": {"name": tool_name, "arguments": ""},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {"index": 0, "function": {"arguments": args_json}}
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 600 + step_idx * 150,
                            "completion_tokens": 65,
                        },
                    },
                ]
                for frame in frames:
                    if delay_sec > 0:
                        time.sleep(delay_sec / 3.0)
                    self._write_chunk(
                        f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode()
                    )
                self._write_chunk(b"data: [DONE]\n\n")
                self._finish_chunked()
                return

            # purpose == "compose"
            answer_text = _build_compose_text(messages)
            mid = max(1, len(answer_text) // 2)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            compose_frames = [
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "reasoning_content": "核对引文编号与口径，撰写带引用的回答。"
                            },
                            "finish_reason": None,
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": answer_text[:mid]},
                            "finish_reason": None,
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": answer_text[mid:]},
                            "finish_reason": "stop",
                        }
                    ]
                },
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 520, "completion_tokens": 58},
                },
            ]
            for frame in compose_frames:
                if delay_sec > 0:
                    time.sleep(delay_sec / 3.0)
                self._write_chunk(
                    f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode()
                )
            self._write_chunk(b"data: [DONE]\n\n")
            self._finish_chunked()

    server = ThreadingHTTPServer((host, port), Handler)
    return server, state


def main() -> None:
    parser = argparse.ArgumentParser(description="Margin 压测用真实工具协议假模型网关")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument(
        "--step-delay-ms",
        type=int,
        default=int(os.environ.get("MOCK_LLM_STEP_DELAY_MS", "0")),
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server, _ = create_server(args.host, args.port, step_delay_ms=args.step_delay_ms)
    log.info(
        "mock_llm_gateway 已启动：http://%s:%s/v1（step_delay_ms=%s）",
        args.host,
        args.port,
        args.step_delay_ms,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
