"""msg_parser 异常层次与标准 HTTP 错误码映射。"""
from __future__ import annotations

from typing import Any


class MsgParserError(Exception):
    """msg_parser 基础异常，携带标准错误码与 HTTP 状态码。"""

    def __init__(self, code: str, message: str = '', status: int = 400, details: dict[str, Any] | None = None) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status = int(status)
        self.details = dict(details or {})

    def to_error_body(self) -> dict[str, Any]:
        err: dict[str, Any] = {'code': self.code, 'message': self.message}
        if self.details:
            err['details'] = self.details
        return {'error': err}


class ContractError(MsgParserError):
    """请求契约或参数校验错误（默认 HTTP 422）。"""

    def __init__(self, code: str, message: str = '', status: int = 422, details: dict[str, Any] | None = None) -> None:
        super().__init__(code=code, message=message or code, status=status, details=details)


class UpstreamTransientError(MsgParserError):
    """上游 Dify / 模型网关临时故障（如 429/502/503/504/网络抖动），允许退避重试。"""

    def __init__(self, code_or_msg: str = 'UPSTREAM_TRANSIENT', status: int = 503, message: str = '') -> None:
        if isinstance(status, int) and message:
            super().__init__(code=str(code_or_msg), message=message, status=status)
        elif isinstance(status, int) and code_or_msg.isupper():
            super().__init__(code=str(code_or_msg), message=str(code_or_msg), status=status)
        else:
            super().__init__(code='UPSTREAM_TRANSIENT', message=str(code_or_msg), status=503)
        self.http_status = self.status


class UpstreamPermanentError(MsgParserError):
    """上游永久性错误（如 400/401/403/404），不重试。"""

    def __init__(self, code_or_msg: str = 'UPSTREAM_PERMANENT', status: int = 400, message: str = '') -> None:
        if isinstance(status, int) and message:
            super().__init__(code=str(code_or_msg), message=message, status=status)
        elif isinstance(status, int) and code_or_msg.isupper():
            super().__init__(code=str(code_or_msg), message=str(code_or_msg), status=status)
        else:
            super().__init__(code='UPSTREAM_PERMANENT', message=str(code_or_msg), status=400)
        self.http_status = self.status


class MsgParserUnavailable(MsgParserError):
    """独立 HTTP msg_parser 服务不可达且 fallback=error 时抛出。"""

    def __init__(self, message: str = 'msg_parser HTTP service unavailable', details: dict[str, Any] | None = None) -> None:
        super().__init__(code='MSG_PARSER_UNAVAILABLE', message=message, status=503, details=details)
