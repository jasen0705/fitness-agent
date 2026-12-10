"""SQLite 持久化；短事务串行化幂等与预算预留。"""
import json
import math
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path


class BudgetExceeded(ValueError):
    """费用预留尚未发生，调用方可在原预算内停止扩展；不能提高额度或跳过核验。"""


def now() -> str:
    """返回当前 UTC 时间的 ISO 格式字符串。"""
    return datetime.now(UTC).isoformat()


def month() -> str:
    """返回东八区当前月份，形如 YYYY-MM。"""
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m")


def encode(data) -> str:
    """将数据序列化为 JSON 字符串（保留非 ASCII，禁止 NaN）。"""
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


class Database:
    """SQLite 持久化封装：用短事务串行化幂等与预算预留。"""

    def __init__(self, path: Path, monthly_budget: float = 100, warning_budget: float = 80):
        """初始化数据库：创建目录、建表并设置预算参数。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.monthly_budget = monthly_budget
        self.warning_budget = warning_budget
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS entities (
                    kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(kind,id)
                );
                CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS costs (
                    key TEXT PRIMARY KEY, month TEXT NOT NULL, reserved REAL NOT NULL,
                    spent REAL NOT NULL DEFAULT 0, status TEXT NOT NULL, usage TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS costs_month ON costs(month);
                CREATE TABLE IF NOT EXISTS personal_records (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, kind TEXT NOT NULL
                        CHECK(kind IN ('meal','measurement','body_status')),
                    event_date TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
                    original_payload TEXT NOT NULL CHECK(json_valid(original_payload)), source_text TEXT NOT NULL,
                    request_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
                    UNIQUE(owner_id,request_id)
                );
                CREATE INDEX IF NOT EXISTS personal_records_window ON personal_records(owner_id,kind,event_date);
                CREATE TABLE IF NOT EXISTS personal_record_revisions (
                    record_id TEXT NOT NULL, owner_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    before_payload TEXT NOT NULL, after_payload TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL,
                    PRIMARY KEY(record_id,owner_id,revision)
                );
                CREATE INDEX IF NOT EXISTS external_sets_date ON entities(json_extract(data,'$.date'))
                    WHERE kind='external_sets';
                CREATE INDEX IF NOT EXISTS sets_session ON entities(json_extract(data,'$.session_id'))
                    WHERE kind='sets';
                CREATE INDEX IF NOT EXISTS sessions_training_date
                    ON entities(date(json_extract(data,'$.created_at'),'+8 hours')) WHERE kind='sessions';
            """)

    def _connection(self):
        """创建 SQLite 连接并配置行工厂与忙等待超时。"""
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def connect(self):
        """上下文管理器：打开连接并在结束时关闭。"""
        conn = self._connection()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """上下文管理器：BEGIN IMMEDIATE 事务，异常时回滚。"""
        conn = self._connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def read(conn, kind, entity_id):
        """读取并反序列化指定实体。"""
        row = conn.execute("SELECT data FROM entities WHERE kind=? AND id=?", (kind, entity_id)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def write(conn, kind, entity_id, data):
        """写入或覆盖指定实体。"""
        conn.execute(
            "INSERT INTO entities(kind,id,data) VALUES(?,?,?) "
            "ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
            (kind, entity_id, encode(data)),
        )
        return data

    def get(self, kind, entity_id):
        """获取单个实体数据。"""
        with self.connect() as conn:
            return self.read(conn, kind, entity_id)

    def list(self, kind, *, connection=None):
        """按写入倒序列出某类实体，可借用调用方快照但不关闭其连接。"""
        with (nullcontext(connection) if connection is not None else self.connect()) as conn:
            rows = conn.execute("SELECT data FROM entities WHERE kind=? ORDER BY rowid DESC", (kind,))
            return [json.loads(row[0]) for row in rows]

    def put(self, kind, entity_id, data):
        """在事务中写入实体。"""
        with self.transaction() as conn:
            return self.write(conn, kind, entity_id, data)

    def update(self, kind, entity_id, **fields):
        """在事务中读取并合并字段后写回。"""
        with self.transaction() as conn:
            data = self.read(conn, kind, entity_id)
            if data is None:
                raise KeyError(f"{kind}/{entity_id}")
            data.update(fields)
            self.write(conn, kind, entity_id, data)
            return data

    def cache_get(self, key):
        """读取缓存值。"""
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def cache_set(self, key, value):
        """写入或覆盖缓存值。"""
        with self.transaction() as conn:
            conn.execute("INSERT INTO cache VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, encode(value)))

    def reserve_cost(self, key, amount):
        """预留预算：校验额度并记录 reserved 成本。"""
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("预算预留不能为负")
        with self.transaction() as conn:
            previous = conn.execute("SELECT status FROM costs WHERE key=?", (key,)).fetchone()
            if previous and previous[0] != "released":
                return False
            total = conn.execute(
                "SELECT COALESCE(SUM(spent+reserved),0) FROM costs WHERE month=?", (month(),)
            ).fetchone()[0]
            if total + amount > self.monthly_budget + 1e-9:
                raise BudgetExceeded("本月模型预算不足，已停止新请求；可稍后重试或调整预算")
            conn.execute(
                "INSERT INTO costs(key,month,reserved,spent,status,usage,created_at) VALUES(?,?,?,0,'reserved','{}',?) "
                "ON CONFLICT(key) DO UPDATE SET month=excluded.month,reserved=excluded.reserved,spent=0,"
                "status='reserved',usage='{}',created_at=excluded.created_at",
                (key, month(), amount, now()),
            )
        return True

    def settle_cost(self, key, amount, usage):
        """结算成本：写入实际花费与用量。"""
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("实际费用不能为负")
        with self.transaction() as conn:
            result = conn.execute("UPDATE costs SET reserved=0,spent=?,status='settled',usage=? WHERE key=?",
                                  (amount, encode(usage), key))
        if result.rowcount:
            from .observability import record_usage

            record_usage(key, amount, usage)

    def release_cost(self, key):
        """释放预留成本。"""
        with self.transaction() as conn:
            conn.execute("UPDATE costs SET reserved=0,status='released' WHERE key=? AND status='reserved'", (key,))

    def budget_summary(self):
        """汇总本月已用、预留与剩余预算。"""
        with self.connect() as conn:
            spent, reserved = conn.execute(
                "SELECT COALESCE(SUM(spent),0),COALESCE(SUM(reserved),0) FROM costs WHERE month=?", (month(),)
            ).fetchone()
        return {"month": month(), "spent": spent, "reserved": reserved, "limit": self.monthly_budget,
                "warning": self.warning_budget, "warning_reached": spent + reserved >= self.warning_budget,
                "remaining": max(0, self.monthly_budget - spent - reserved)}

    def cost_history(self):
        """返回最近 100 条成本记录。"""
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT key,month,reserved,spent,status,usage,created_at FROM costs ORDER BY created_at DESC LIMIT 100"
            )]
