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
from huaxia.repo_parser.mq_format import (
    ALL_REPO_KAFKA_TOPICS_DEFAULT,
    REPO_MQ_TOPIC_DEFAULT,
    REPO_TOPIC_COLLATERAL_MATCH_DEFAULT,
    REPO_TOPIC_COLLATERAL_VERIFY_DEFAULT,
    REPO_TOPIC_DEAL_DEFAULT,
    REPO_TOPIC_MESSAGE_DEFAULT,
    REPO_TOPIC_QUOTE_DEFAULT,
    build_repo_mq_messages,
    build_repo_raw_message_mq_item,
    evaluate_repo_deal_condition,
    get_configured_repo_topics,
)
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
    'ALL_REPO_KAFKA_TOPICS_DEFAULT',
    'EmbeddedRepoParserDriver',
    'HttpRepoParserDriver',
    'REPO_BUSINESS_COLUMNS',
    'REPO_MQ_TOPIC_DEFAULT',
    'REPO_TOPIC_COLLATERAL_MATCH_DEFAULT',
    'REPO_TOPIC_COLLATERAL_VERIFY_DEFAULT',
    'REPO_TOPIC_DEAL_DEFAULT',
    'REPO_TOPIC_MESSAGE_DEFAULT',
    'REPO_TOPIC_QUOTE_DEFAULT',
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
    'build_repo_raw_message_mq_item',
    'build_repo_parser_driver',
    'build_repo_pipeline_from_env',
    'enrich_repo_result_with_fuzzy_entities',
    'evaluate_repo_deal_condition',
    'format_repo_rate',
    'get_configured_repo_topics',
    'make_repo_parser_handler',
    'parse_repo_payload',
    'parse_repo_request',
    'sync_repo_deals',
]
