"""手动直连诊断，不写配置或训练库；--live才发送请求，平台用量不进入应用账本。"""
import argparse
import json
from urllib.parse import urlparse

import httpx
from fitness_agent.config import Settings
from fitness_agent.jev_client import validate_answers


def requests_for(settings, service):
    """主对话和JEV分别使用自己的地址、密钥和协议，不跨服务借用凭据。"""
    specs = []
    if service in {'chat', 'all'}:
        base = settings.chat_api_base_url or settings.api_base_url
        key = settings.chat_api_key or (settings.api_key if urlparse(base).hostname == urlparse(settings.api_base_url).hostname else '')
        payload = {'model': settings.chat_model or settings.vision_model,
            'messages': [{'role': 'user', 'content': '只回复OK'}], 'max_tokens': 16, 'stream': False}
        if urlparse(base).hostname == 'api.deepseek.com':
            payload['thinking'] = {'type': 'disabled'}
        specs.append(('主对话', base.rstrip('/') + '/chat/completions', key, payload, None))
    if service in {'jev', 'all'}:
        questions = {'connection_marker': {'type': 'noul', 'instructions': '只判断state.marker是否等于connected；是则1，否则0。'}}
        payload = {'model': settings.jev_model, 'state': {'marker': 'connected'}, 'questions': questions}
        specs.append(('JEV', settings.jev_api_base_url.rstrip('/') + '/v1/systemone',
            settings.jev_api_key, payload, questions))
    return specs


def safe_text(value, settings):
    """限制输出长度并遮盖已配置密钥，即使供应商错误正文回显凭据也不照原样打印。"""
    text = json.dumps(value, ensure_ascii=False)
    for secret in (settings.api_key, settings.chat_api_key, settings.jev_api_key):
        if secret:
            text = text.replace(secret, '[密钥已隐藏]')
    return text[:1200]


def main(argv=None):
    """默认仅预览配置；手动真实测试每个服务至多一次请求，不自动重试。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service', choices=['chat', 'jev', 'all'], default='all', help='chat=主对话；jev=语义接口；all=两者')
    parser.add_argument('--live', action='store_true', help='实际发送最小请求，可能消耗平台额度；不走应用账本')
    args = parser.parse_args(argv)
    settings = Settings()
    specs = requests_for(settings, args.service)
    failed = False
    for name, url, key, payload, questions in specs:
        target = urlparse(url)
        print(f'\n[{name}] {target.hostname}{target.path} | 模型：{payload["model"]}')
        if not key:
            print('缺少此服务的密钥，未发送请求。')
            failed = True
            continue
        if name == 'JEV' and settings.jev_trial_expired:
            print('项目设置的JEV试用期已到期，未发送请求；请先核实平台额度及项目设置。')
            failed = True
            continue
        if not args.live:
            print('配置已读取；预览模式未发送请求。加 --live 才实际测试。')
            continue
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.post(url, headers={'Authorization': 'Bearer ' + key}, json=payload)
            print(f'HTTP {response.status_code}')
            try:
                data = response.json()
            except ValueError:
                print('返回内容不是JSON，不能视为有效模型响应。')
                failed = True
                continue
            if response.status_code != 200:
                error = data.get('error', data) if isinstance(data, dict) else data
                print('服务返回：', safe_text(error, settings))
                if target.hostname == 'api.deepseek.com' and response.status_code == 402:
                    print('DeepSeek官方错误码：余额不足；与JEV连接无关。')
                failed = True
            elif questions:
                result = validate_answers(data, questions)
                print('有效JEV响应：', safe_text(result, settings))
            else:
                reply = data['choices'][0]['message'].get('content')
                if not isinstance(reply, str) or not reply.strip():
                    raise ValueError('HTTP200但没有可读回答')
                print('回答：', safe_text(reply, settings))
        except httpx.RequestError as error:
            print(f'网络请求失败：{type(error).__name__}，本次不自动重试。')
            failed = True
        except (ValueError, KeyError, TypeError, IndexError):
            print('响应结构或内容无效；HTTP200不等于有效模型结果。')
            failed = True
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
