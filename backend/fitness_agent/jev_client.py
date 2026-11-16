"""旧Jev入口保留兼容，统一客户端处理实际请求。"""
from .decision_client import DecisionClient, httpx, validate_answers

__all__ = ['JevClient', 'httpx', 'validate_answers']


class JevClient(DecisionClient):
    """历史视频和对照脚本明确固定Jev，避免默认后端变化改变旧实验。"""

    def __init__(self, settings, db):
        """保留旧构造签名和Jev独立到期限制。"""
        super().__init__(settings, db, provider='jev')
