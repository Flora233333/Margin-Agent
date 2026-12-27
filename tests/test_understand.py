"""理解题目：模型回复的解析和失败退回。"""

from fakes import FakeLLM

from margin.understand import understand

QUESTION = "广晟控股2022年的营业收入是多少亿元？"


def test_reply_wrapped_in_code_block_is_parsed():
    """代码块包裹或误带非法 degraded 字段：照样取出标题和格式，且 degraded 为 False。"""
    llm = FakeLLM([], understand='好的。\n```json\n{"title": "广晟控股 2022 年营业收入", '
                                 '"label": "广晟控股 · 2022 年营业收入（亿元）", '
                                 '"answer_format": "num", "research": true, '
                                 '"degraded": "unknown"}\n```')

    understood = understand(llm, QUESTION)

    assert (understood.title, understood.answer_format) == ("广晟控股 2022 年营业收入", "num")
    assert understood.label == "广晟控股 · 2022 年营业收入（亿元）"
    assert (understood.research, understood.degraded) == (True, False)


def test_unusable_reply_falls_back_instead_of_failing():
    """格式不认识或报错：退回问题前 20 字 + text 并标 degraded=True，不让整题失败。"""
    llm = FakeLLM([], understand='{"title": "广晟控股营收", "answer_format": "money"}')

    understood = understand(llm, QUESTION)

    assert (understood.title, understood.answer_format) == (QUESTION[:20], "text")
    assert understood.degraded is True


def test_wait_understood_propagates_inner_timeout_error_without_busy_spin():
    """后台理解 Future 自身抛内建 TimeoutError 结束时，_wait_understood 必须单次即抛出不空转。"""
    from concurrent.futures import Future

    import pytest

    from margin.worker import _wait_understood

    class DummyKeeper:
        def __init__(self) -> None:
            self.checks = 0

        def check_stop(self) -> bool:
            self.checks += 1
            if self.checks > 3:
                raise AssertionError("_wait_understood 陷入了 TimeoutError 忙循环")
            return False

    fut: Future[tuple[str, str | None]] = Future()
    fut.set_exception(TimeoutError("db socket timed out"))
    keeper = DummyKeeper()

    with pytest.raises(TimeoutError, match="db socket timed out"):
        _wait_understood(fut, keeper)  # type: ignore[arg-type]
    assert keeper.checks == 1
