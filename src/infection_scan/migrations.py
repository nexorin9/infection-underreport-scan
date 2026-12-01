"""版本化 schema 迁移：按版本号顺序执行，**可重复执行且幂等**。

迁移脚本放在与本模块同级的 ``migrations/`` 目录里，文件名形如
``001_init.sql``、``002_ledger_scan_index.sql``：**前缀数字即版本号**，
按数字升序执行。

三条纪律：

1. **每个版本只执行一次** —— 执行记录写进 ``schema_migrations`` 表，
   连跑两次第二次什么都不做（表结构逐字不变）；
2. **中途失败可续** —— 已执行的版本留在 ``schema_migrations`` 里，
   重跑从失败那一版继续，不会把已建好的表推倒重来；
3. **脚本本身幂等** —— 尽量写成 ``IF NOT EXISTS``，即便有人手工重放
   某个 ``.sql`` 文件也不会炸（测试会真的重放一次验这条）。

另外还守一条**历史不可改**的纪律：已执行版本的脚本文件内容被改动过
（sha256 对不上）→ 直接报错 ``MIGRATION_CHECKSUM_MISMATCH``。
已经落库的库不能靠改历史 SQL 来「升级」——要改就发新版本。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

__all__ = [
    "MIGRATION_ERROR_CODES",
    "Migration",
    "MigrationError",
    "apply_migrations",
    "applied_versions",
    "current_version",
    "discover_migrations",
    "ensure_migrations_table",
    "migrations_dir",
    "read_migration",
]


#: 迁移目录名（与本模块同级）
MIGRATIONS_DIRNAME = "migrations"

#: 版本登记表
SCHEMA_MIGRATIONS_TABLE = "schema_migrations"

#: 迁移文件名形如 ``001_init.sql``
_FILENAME_RE = re.compile(r"^(\d{3,})_([A-Za-z0-9_\-]+)\.sql$")


MIGRATION_ERROR_CODES: dict[str, str] = {
    "MIGRATION_DIR_MISSING": "迁移脚本目录不存在",
    "MIGRATION_FILE_MISSING": "迁移脚本文件不存在",
    "MIGRATION_FILENAME_INVALID": "迁移脚本文件名不合法",
    "MIGRATION_SQL_EMPTY": "迁移脚本内容为空",
    "MIGRATION_APPLY_FAILED": "迁移执行失败",
    "MIGRATION_CHECKSUM_MISMATCH": "已执行的迁移脚本被改动过",
    "MIGRATION_TABLE_FAILED": "版本登记表建表失败",
}


class MigrationError(RuntimeError):
    """迁移错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Migration:
    """一个版本的迁移脚本。"""

    version: str
    name: str
    path: Path
    sql: str

    @property
    def checksum(self) -> str:
        """脚本内容的 sha256（用来发现「历史被改过」）。"""

        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()

    def describe(self) -> str:
        return f"{self.version}_{self.name}"


def _now() -> str:
    import datetime as dt

    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def migrations_dir(base: Path | str | None = None) -> Path:
    """迁移脚本目录（默认与本模块同级）。"""

    root = Path(base) if base is not None else Path(__file__).resolve().parent
    return root / MIGRATIONS_DIRNAME


def read_migration(path: Path | str) -> Migration:
    """读一个迁移脚本并解析出版本号。

    文件名不合规 / 内容为空 → 抛 :class:`MigrationError`（带稳定错误码）。
    """

    file_path = Path(path)
    if not file_path.exists():
        raise MigrationError(
            f"迁移脚本不存在：{file_path}", "MIGRATION_FILE_MISSING"
        )
    match = _FILENAME_RE.match(file_path.name)
    if match is None:
        raise MigrationError(
            f"迁移脚本文件名不合法：{file_path.name}（应为 NNN_名称.sql，NNN 为版本号）",
            "MIGRATION_FILENAME_INVALID",
        )
    sql = file_path.read_text(encoding="utf-8")
    if not sql.strip():
        raise MigrationError(
            f"迁移脚本内容为空：{file_path}", "MIGRATION_SQL_EMPTY"
        )
    return Migration(
        version=match.group(1),
        name=match.group(2),
        path=file_path,
        sql=sql,
    )


def discover_migrations(base: Path | str | None = None) -> tuple[Migration, ...]:
    """列出全部迁移脚本（按版本号升序）。

    目录不存在 → 抛 ``MIGRATION_DIR_MISSING``（不静默当成「没有要迁的」，
    那样会把「脚本没打包进来」和「库已是最新」混为一谈）。
    """

    directory = migrations_dir(base)
    if not directory.is_dir():
        raise MigrationError(
            f"迁移脚本目录不存在：{directory}", "MIGRATION_DIR_MISSING"
        )
    migrations = [
        read_migration(item)
        for item in sorted(directory.iterdir())
        if item.is_file() and item.suffix.lower() == ".sql"
    ]
    versions = [item.version for item in migrations]
    duplicates = sorted({item for item in versions if versions.count(item) > 1})
    if duplicates:
        raise MigrationError(
            f"迁移版本号重复：{duplicates}", "MIGRATION_FILENAME_INVALID"
        )
    return tuple(sorted(migrations, key=lambda item: item.version))


def ensure_migrations_table(conn: sqlite3.Connection) -> None:
    """建版本登记表（幂等）。"""

    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {SCHEMA_MIGRATIONS_TABLE} (
                version    TEXT PRIMARY KEY,
                name       TEXT NOT NULL DEFAULT '',
                checksum   TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )
            """
        )
    except sqlite3.Error as exc:
        raise MigrationError(
            f"版本登记表建表失败：{exc}", "MIGRATION_TABLE_FAILED"
        ) from exc


def applied_versions(conn: sqlite3.Connection) -> tuple[str, ...]:
    """已执行的版本号（升序）。"""

    ensure_migrations_table(conn)
    try:
        rows = conn.execute(
            f"SELECT version FROM {SCHEMA_MIGRATIONS_TABLE} ORDER BY version ASC"
        ).fetchall()
    except sqlite3.Error as exc:
        raise MigrationError(
            f"版本登记表读取失败：{exc}", "MIGRATION_TABLE_FAILED"
        ) from exc
    return tuple(str(row[0]) for row in rows)


def current_version(conn: sqlite3.Connection) -> str:
    """当前库结构对应的版本号（空库 → 空串）。"""

    versions = applied_versions(conn)
    return versions[-1] if versions else ""


def _recorded_checksums(conn: sqlite3.Connection) -> dict[str, str]:
    ensure_migrations_table(conn)
    try:
        rows = conn.execute(
            f"SELECT version, checksum FROM {SCHEMA_MIGRATIONS_TABLE}"
        ).fetchall()
    except sqlite3.Error as exc:
        raise MigrationError(
            f"版本登记表读取失败：{exc}", "MIGRATION_TABLE_FAILED"
        ) from exc
    return {str(row[0]): str(row[1]) for row in rows}


def apply_migrations(
    conn: sqlite3.Connection,
    *,
    base: Path | str | None = None,
    target_version: str | None = None,
) -> tuple[str, ...]:
    """把库迁到最新版本，返回**本次新执行**的版本号。

    * 已执行的版本跳过（幂等）；
    * ``target_version`` 给定时只迁到该版本为止（测试用：先迁到 001，
      再补 002，验证「版本化补齐」这条路径）；
    * 已执行版本的脚本内容被改过 → 抛 ``MIGRATION_CHECKSUM_MISMATCH``。
    """

    migrations = discover_migrations(base)
    ensure_migrations_table(conn)
    recorded = _recorded_checksums(conn)

    for migration in migrations:
        known = recorded.get(migration.version)
        if known is not None and known and known != migration.checksum:
            raise MigrationError(
                f"已执行的迁移 {migration.describe()} 的脚本内容被改动过"
                f"（记录 {known[:12]}… ≠ 现存 {migration.checksum[:12]}…）；"
                f"已落库的版本不许改历史，要改请发新版本",
                "MIGRATION_CHECKSUM_MISMATCH",
            )

    done = set(applied_versions(conn))
    newly_applied: list[str] = []
    for migration in migrations:
        if target_version is not None and migration.version > target_version:
            break
        if migration.version in done:
            continue
        try:
            conn.executescript(migration.sql)
            conn.execute(
                f"INSERT OR REPLACE INTO {SCHEMA_MIGRATIONS_TABLE} "
                f"(version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, migration.checksum, _now()),
            )
        except sqlite3.Error as exc:
            raise MigrationError(
                f"迁移 {migration.describe()} 执行失败：{exc}",
                "MIGRATION_APPLY_FAILED",
            ) from exc
        newly_applied.append(migration.version)
    return tuple(newly_applied)


def schema_snapshot(conn: sqlite3.Connection) -> tuple[tuple[str, str, str], ...]:
    """取库结构快照（类型 + 对象名 + SQL），用于「连跑两次结构不变」的断言。"""

    rows = conn.execute(
        "SELECT type, name, COALESCE(sql, '') FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return tuple((str(row[0]), str(row[1]), str(row[2])) for row in rows)


def iter_migration_names(migrations: Iterable[Migration] | None = None) -> tuple[str, ...]:
    """迁移名列表（doctor 自检与日志用）。"""

    items = migrations if migrations is not None else discover_migrations()
    return tuple(item.describe() for item in items)
