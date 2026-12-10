"""repo_parser：华夏理财资金（回购 / 同业拆借）解析服务包（内置加固模糊匹配四类实体识别与不可变 MQ 报文构造）。"""
from __future__ import annotations

from huaxia.repo_parser.business_view import (
    REPO_BUSINESS_COLUMNS,
    build_repo_business_rows,
    format_repo_rate,
)
from huaxia.repo_parser.contracts import (
    RepoContractError,
    RepoParseOptions,
    RepoParseRequest,
    RepoParseResponse,
    RepoParserError,
    parse_repo_request,
)
from huaxia.repo_parser.driver import (
    EmbeddedRepoParserDriver,
    HttpRepoParserDriver,
    RepoParserDriver,
    build_repo_parser_driver,
)
from huaxia.repo_parser.fuzzy_enrichment import enrich_repo_result_with_fuzzy_entities
from huaxia.repo_parser.mq_format import REPO_MQ_TOPIC_DEFAULT, build_repo_mq_messages
from huaxia.repo_parser.pipeline import (
    REPO_PARSER_SCHEMA_VERSION,
    RepoPipeline,
    parse_repo_payload,
)
from huaxia.repo_parser.rules import RepoRuleEngine, RepoRuleOutcome, sync_repo_deals
from huaxia.repo_parser.service import (
    RepoParserHTTPServer,
    build_repo_pipeline_from_env,
    make_repo_parser_handler,
)

__all__ = [
    'EmbeddedRepoParserDriver',
    'HttpRepoParserDriver',
    'REPO_BUSINESS_COLUMNS',
    'REPO_MQ_TOPIC_DEFAULT',
    'REPO_PARSER_SCHEMA_VERSION',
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
    'build_repo_mq_messages',
    'build_repo_parser_driver',
    'build_repo_pipeline_from_env',
    'enrich_repo_result_with_fuzzy_entities',
    'format_repo_rate',
    'make_repo_parser_handler',
    'parse_repo_payload',
    'parse_repo_request',
    'sync_repo_deals',
]
