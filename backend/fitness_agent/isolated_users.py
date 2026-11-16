"""少量受邀用户的分库入口：身份先确定，业务、检索、缓存和检查点再进入各自应用。"""
import hashlib
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from .api import create_app, get_access_token
from .config import Settings


class Tester(BaseModel):
    """受邀身份仅由本机维护；请求不能指定身份、路径或模型配置。"""
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,31}$')
    access_token: SecretStr = Field(min_length=32, max_length=128)
    monthly_budget: float = Field(gt=0, le=100, allow_inf_nan=False)


class TesterRegistry(BaseModel):
    """一次最多五名测试用户；每人独立预算，注册表不通过HTTP公开。"""
    model_config = ConfigDict(extra='forbid', strict=True)
    testers: list[Tester] = Field(min_length=1, max_length=5)


def token_digest(value):
    """拒绝空白与非ASCII凭据，同时兼容个人模式已有的ASCII访问码。"""
    if not value or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError('访问码必须使用不含空白的ASCII可见字符')
    return hashlib.sha256(value.encode('ascii')).digest()


def load_testers(settings, registry_path):
    """先验证全部身份和目录不重叠，再创建应用；不迁移或复制已有个人数据。"""
    path = Path(registry_path).resolve()
    try:
        registry = TesterRegistry.model_validate_json(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('测试用户注册表无法读取或格式无效，请检查本机配置') from None
    root = path.parent / 'data'
    directories = [settings.data_dir.resolve()]
    identities, tokens, profiles = set(), set(), []
    for tester in registry.testers:
        token = tester.access_token.get_secret_value()
        digest = token_digest(token)
        directory = (root / tester.id).resolve()
        if tester.id == 'owner' or tester.id in identities or digest in tokens:
            raise ValueError('测试用户身份或访问码重复')
        if any(directory.is_relative_to(old) or old.is_relative_to(directory) for old in directories):
            raise ValueError('用户数据目录不能相同或相互包含')
        if path.is_relative_to(directory) or path.is_relative_to(settings.data_dir.resolve()):
            raise ValueError('测试用户注册表必须位于所有用户数据目录之外')
        # 本机管理员仍需保护文件权限；拒绝联接，避免目录替换后误连另一用户数据库。
        if any(parent.is_symlink() or parent.is_junction() for parent in [root / tester.id, *(root / tester.id).parents]):
            raise ValueError('用户数据目录不支持符号链接或目录联接')
        identities.add(tester.id)
        tokens.add(digest)
        directories.append(directory)
        profiles.append((tester.id, settings.model_copy(update={
            'data_dir': directory, 'access_token': token,
            'monthly_budget': tester.monthly_budget, 'warning_budget': tester.monthly_budget * 0.8,
            'asr_vocabulary': {}})))
    owner_token = get_access_token(settings)
    if token_digest(owner_token) in tokens:
        raise ValueError('测试访问码不能与个人访问码相同')
    return owner_token, profiles


class UserRouter:
    """只按服务端登记的访问码分流；整个请求连同流式与后台处理留在同一应用。"""
    def __init__(self, app, owner, users):
        """公有静态页面复用个人应用，所有API必须先匹配已登记身份。"""
        self.app, self.owner, self.users = app, owner, users

    async def __call__(self, scope, receive, send):
        """鉴权在读取正文、查询数据库或启动任务前完成，重复凭据拒绝处理。"""
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if not scope['path'].startswith('/api/'):
            return await self.owner(scope, receive, send)
        headers = [value for name, value in scope.get('headers', []) if name.lower() == b'x-access-token']
        token = headers[0].decode('latin-1') if len(headers) == 1 else ''
        ambiguous = len(headers) > 1
        if not token and not ambiguous and scope['path'].startswith('/api/media/'):
            values = parse_qs(scope.get('query_string', b'').decode('latin-1'), keep_blank_values=True).get('token', [])
            token = values[0] if len(values) == 1 else ''
        try:
            target = self.users.get(token_digest(token)) if not ambiguous else None
        except ValueError:
            target = None
        if target is None:
            return await JSONResponse({'detail': '请输入个人访问码'}, status_code=401, headers={
                'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY'})(scope, receive, send)
        return await target(scope, receive, send)


def create_service_app(settings=None, *, testers_path=None, run_workers=True):
    """保持默认个人模式；显式指定注册表才启用受邀测试分库，不创建任何账户配置。"""
    settings = settings or Settings()
    if testers_path is None:
        return create_app(settings, run_workers=run_workers)
    owner_token, profiles = load_testers(settings, testers_path)
    owner = create_app(settings, run_workers=run_workers)
    instances = {'owner': owner, **{identity: create_app(profile, run_workers=run_workers) for identity, profile in profiles}}
    users = {token_digest(owner_token): owner}
    users.update({token_digest(profile.access_token): instances[identity] for identity, profile in profiles})

    @asynccontextmanager
    async def lifespan(app):
        """所有用户各自恢复任务并关闭执行器，部分启动失败也退出已启动实例。"""
        async with AsyncExitStack() as stack:
            for instance in instances.values():
                await stack.enter_async_context(instance.router.lifespan_context(instance))
            yield

    gateway = Starlette(lifespan=lifespan)
    gateway.state.instances = instances
    gateway.add_middleware(UserRouter, owner=owner, users=users)
    return gateway
