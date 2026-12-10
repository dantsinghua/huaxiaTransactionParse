"""规则层封装：确定性规则内核、片段级解析报告与残余文本遮罩。"""
from __future__ import annotations

from .engine import RuleEngine, RuleHints, RuleOutcome
from .masking import mask_residual, mask_residual_with_tokens
from .report import (
    ALLOWED_FIELDS_RECEIVED,
    ALLOWED_FIELDS_SENT,
    LLM_FIELD_ALIASES,
    Candidate,
    ConsumedToken,
    ParseReport,
    SegmentReport,
    SegmentStatus,
    SpeechAct,
    allowed_fields_for,
    build_parse_report,
)

__all__ = [
    'ALLOWED_FIELDS_RECEIVED',
    'ALLOWED_FIELDS_SENT',
    'LLM_FIELD_ALIASES',
    'Candidate',
    'ConsumedToken',
    'ParseReport',
    'RuleEngine',
    'RuleHints',
    'RuleOutcome',
    'SegmentReport',
    'SegmentStatus',
    'SpeechAct',
    'allowed_fields_for',
    'build_parse_report',
    'mask_residual',
    'mask_residual_with_tokens',
]
