"""统一的领域错误，由 FastAPI 异常处理器转成 JSON 响应。"""

from __future__ import annotations

from typing import Any, Optional


class DomainError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class CorrectionRejected(DomainError):
    """提交更正时，按当时已发档位已无法满足全部接缝 —— 退回。"""

    def __init__(self, correction: dict[str, Any], conflict: dict[str, Any]) -> None:
        super().__init__(
            status_code=409,
            code="CORRECTION_REJECTED",
            message="更正被退回：按提交时已发档位，全部接缝已不存在共同解；原接缝与工单继续照用。",
            details={"correction": correction, "conflict": conflict},
        )
