"""repo_parser：华夏理财资金（回购 / 同业拆借）独立解析服务与嵌入式引擎。

核心能力：
1. 规则优先快路径（Rule-First Fast Path）：纯确定性规则可消化的行情、对券/验券清单、明确要素报价/修改/撤单直接返回（`fast_path=True`），零大模型调用耗时；
2. 独立成交判定与全新成交 ID：识别资金六要素齐备确认单、口头拍板成交与正式资金成交回执，签发与询价 ID（`i-...`）完全隔离的全新成交 ID（`rd-...`），支持新增成交、修改成交、撤销成交；
3. 规则与大模型冲突风险标记：当开启大模型辅助且模型输出与确定性规则槽位或证据约束冲突时，保留确定性规则结果并在 `review_flags` / `parser_trace.risk_flags` 输出显式风险标记（`LLM_DISAGREE`、`RISK_RULE_LLM_CONFLICT:*`）；
4. 业务可感知精简输出：支持跑批表样与测试页面直接消费标准化业务字段。
"""
from __future__ import annotations

from .business_view import (
    REPO_BUSINESS_COLUMNS,
    build_repo_business_rows,
    format_repo_rate,
)
from .contracts import (
    RepoContractError,
    RepoParseOptions,
    RepoParseRequest,
    RepoParseResponse,
    RepoParserError,
    parse_repo_request,
)
from .driver import (
    EmbeddedRepoParserDriver,
    HttpRepoParserDriver,
    RepoParserDriver,
    build_repo_parser_driver,
)
from .pipeline import RepoPipeline, parse_repo_payload
from .rules import RepoRuleEngine, RepoRuleOutcome
from .service import (
    RepoParserHTTPServer,
    build_repo_pipeline_from_env,
    make_repo_parser_handler,
)

__all__ = [
    'EmbeddedRepoParserDriver',
    'HttpRepoParserDriver',
    'REPO_BUSINESS_COLUMNS',
    'RepoContractError',
    'RepoParseOptions',
    'RepoParseRequest',
    'RepoParseResponse',
    'RepoParserDriver',
    'RepoParserError',
    'RepoParserHTTPServer',
    'RepoPipeline',
    'RepoRuleEngine',
    'RepoRuleOutcome',
    'build_repo_business_rows',
    'build_repo_parser_driver',
    'build_repo_pipeline_from_env',
    'format_repo_rate',
    'make_repo_parser_handler',
    'parse_repo_payload',
    'parse_repo_request',
]
