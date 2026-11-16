"""把已下载并带版本清单的 MIT 动作文字资料导入独立参考表。"""
import argparse
import json

from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.reference_data import import_reference_dataset


def main():
    """使用配置目录或显式目录导入，打印条目数及版本，不处理图片或 GIF。"""
    settings = Settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=settings.data_dir / "reference" / "exercises-dataset")
    args = parser.parse_args()
    db = Database(settings.db_path, settings.monthly_budget, settings.warning_budget)
    result = import_reference_dataset(db, args.directory)
    print(json.dumps({key: result[key] for key in ("count", "written", "commit", "media_enabled")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
