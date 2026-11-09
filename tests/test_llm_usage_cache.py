"""tests/test_llm_usage_cache.py

锁定 llm_client._normalize_openai_usage 的缓存字段抽取契约：
主 LLM 路径（LiteLLM / OpenAI 兼容流式）此前只抽 prompt/completion/total tokens，
漏掉 prompt cache 字段，导致 _record_token_usage 永远算不出 cache_hit_rate。
本测试确保两种缓存来源（LiteLLM 顶层 / OpenAI 原生 details）都被正确归一化到
cache_read_tokens / cache_creation_tokens 规范键，与 Claude Code 路径输出同构。
"""

import pytest

from forge.llm_client import _normalize_openai_usage


def test_base_fields_only():
    """无缓存字段：仅基础三件套，不污染缓存键。"""
    out = _normalize_openai_usage({
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
    })
    assert out == {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
    }
    assert "cache_read_tokens" not in out
    assert "cache_creation_tokens" not in out


def test_openai_native_details():
    """OpenAI 原生 prompt 缓存：字段在 prompt_tokens_details 内。"""
    out = _normalize_openai_usage({
        "prompt_tokens": 1000,
        "completion_tokens": 50,
        "total_tokens": 1050,
        "prompt_tokens_details": {
            "cached_tokens": 700,
            "cache_read_tokens": 700,
            "cache_creation_tokens": 300,
        },
    })
    assert out["cache_read_tokens"] == 700
    assert out["cache_creation_tokens"] == 300
    assert out["prompt_tokens"] == 1000


def test_litellm_top_level():
    """LiteLLM / Anthropic 归一化：缓存字段在顶层。"""
    out = _normalize_openai_usage({
        "prompt_tokens": 2000,
        "completion_tokens": 80,
        "total_tokens": 2080,
        "cache_read_input_tokens": 1500,
        "cache_creation_input_tokens": 500,
    })
    assert out["cache_read_tokens"] == 1500
    assert out["cache_creation_tokens"] == 500


def test_both_sources_top_level_wins():
    """双源并存：顶层优先，不与 details 相加（避免重复计数）。"""
    out = _normalize_openai_usage({
        "prompt_tokens": 2000,
        "completion_tokens": 80,
        "total_tokens": 2080,
        "cache_read_input_tokens": 1500,
        "cache_creation_input_tokens": 500,
        "prompt_tokens_details": {
            "cache_read_tokens": 999,
            "cache_creation_tokens": 888,
        },
    })
    assert out["cache_read_tokens"] == 1500
    assert out["cache_creation_tokens"] == 500


def test_zero_cache_not_polluted():
    """缓存字段全 0：不写缓存键（与 Claude Code 路径一致）。"""
    out = _normalize_openai_usage({
        "prompt_tokens": 300,
        "completion_tokens": 40,
        "total_tokens": 340,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "prompt_tokens_details": {"cache_read_tokens": 0, "cache_creation_tokens": 0},
    })
    assert "cache_read_tokens" not in out
    assert "cache_creation_tokens" not in out
    assert out["total_tokens"] == 340


def test_non_dict_returns_empty():
    """非 dict 输入（None / 字符串）安全返回空 dict。"""
    assert _normalize_openai_usage(None) == {}
    assert _normalize_openai_usage("nope") == {}
    assert _normalize_openai_usage(123) == {}


def test_missing_total_derived_later():
    """total_tokens 缺失：归一化时记为 0，由调用方（llm_client 流末）补齐。"""
    out = _normalize_openai_usage({"prompt_tokens": 10, "completion_tokens": 5})
    assert out["total_tokens"] == 0
    assert out["prompt_tokens"] == 10
    assert out["completion_tokens"] == 5
