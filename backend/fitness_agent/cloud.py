"""独立云端后端入口：使用持久目录与个人访问码，前端可单独托管于 Vercel。"""
import os

from .api import create_app
from .config import Settings


def create_cloud_app():
    """云端强制个人访问码和明确前端来源；沿用已有数据、任务与业务接口。"""
    settings = Settings()
    if len(settings.access_token) < 24 or settings.access_token.startswith('replace-with-'):
        raise ValueError('云端请设置至少 24 位的 FITNESS_ACCESS_TOKEN，仅在后端配置，不写入 VITE 变量')
    if not settings.allowed_origins:
        raise ValueError('云端请设置 FITNESS_ALLOWED_ORIGINS 为 Vercel 正式域名的 JSON 数组')
    return create_app(settings, observation_environment='cloud')


def main():
    """单进程运行 SQLite 后端，端口由容器平台 PORT 环境变量指定。"""
    import uvicorn

    uvicorn.run('fitness_agent.cloud:create_cloud_app', factory=True, host='0.0.0.0',
                port=int(os.environ.get('PORT', '8080')), workers=1, access_log=False)


if __name__ == '__main__':
    main()
