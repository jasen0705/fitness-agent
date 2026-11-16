import argparse
import os
import tempfile
from pathlib import Path

import uvicorn


def main():
    """配置临时目录并启动个人服务；显式传注册表时为受邀测试用户分库。"""
    parser = argparse.ArgumentParser(description='练记本地服务')
    parser.add_argument('--testers', type=Path, help='受邀测试用户注册表；不指定则保持原个人模式')
    args = parser.parse_args()
    # Uploaded multipart files must not spool into the system drive's default Temp directory.
    runtime_tmp = Path(__file__).resolve().parents[2] / ".cache" / "tmp"
    runtime_tmp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = str(runtime_tmp)
    tempfile.tempdir = str(runtime_tmp)
    from .isolated_users import create_service_app

    # Disable access logs: video URLs carry a short-lived-in-browser access token.
    uvicorn.run(create_service_app(testers_path=args.testers), host="127.0.0.1", port=8765, access_log=False)


if __name__ == "__main__":
    main()
