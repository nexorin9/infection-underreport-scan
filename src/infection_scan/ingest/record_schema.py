"""CaseRecord 内部统一结构的**机读契约**与一致性对拍工具。

三条取数形态（只读 SQL 视图 / 文件投递 / 集成平台 REST+HL7）必须产出同一份
``CaseRecord``。本模块把「同一份」这件事从口头约定变成机器可查的清单：

* 字段名 / 类型 / 必填 / 空值约定 → ``case_record_schema.json``（唯一真源，
  三路 adapter 与对拍测试都读它，避免各写各的）；
* :func:`compare_records` → 逐字段比对两条记录，**顺序与内容**都算，返回差异
  路径清单（对拍测试据此断言「逐字段相等」）；
* :func:`validate_record` → 按契约检查一条记录的类型与空值约定。

**为什么要有机器可查的清单**：三路 adapter 各自写一份字段表，迟早会漂 ——
有人给文件路加了个字段、忘了给接口路加，产出件就少一列，而且**测不出来**。
清单只有一份，漂了就红。

**空值约定（全项目统一，不许各路自创）**：

* ``None`` / ``null`` = **该来源未取到** → 该要素**不可判**（``undetermined``）；
* ``[]`` = **取到了但为空集合** → 要素缺失（``missing``）；
* ``""`` = 该字段在载体里没有值（与「未取到」不是一回事，如院感科导出里科室编码留空）。

JSON 的位置：随包分发在 ``infection_scan/ingest/case_record_schema.json``；
也可用环境变量 ``INFECTION_SCAN_RECORD_SCHEMA`` 指向院内自定义副本。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_FILENAME = "case_record_schema.json"

#: 环境变量：指向院内自定义的契约副本
SCHEMA_ENV_VAR = "INFECTION_SCAN_RECORD_SCHEMA"


def _packaged_schema_path() -> Path:
    return Path(__file__).resolve().parent / SCHEMA_FILENAME


def resolve_schema_path() -> Path:
    """定位契约 JSON：环境变量优先，其次随包副本。"""

    override = (os.environ.get(SCHEMA_ENV_VAR) or "").strip()
    if override:
        return Path(override).expanduser()
    return _packaged_schema_path()


@lru_cache(maxsize=4)
def _load(path_text: str) -> dict[str, Any]:
    path = Path(path_text)
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"契约文件格式不对（应为 JSON 对象）：{path}")
    return payload


@lru_cache(maxsize=1)
def record_schema() -> dict[str, Any]:
    """读出契约（带缓存；改了文件请重开进程或清缓存）。"""

    path = resolve_schema_path()
    if not path.exists():
        raise FileNotFoundError(
            f"找不到 CaseRecord 契约文件：{path}；"
            f"可用环境变量 {SCHEMA_ENV_VAR} 指向院内副本"
        )
    return _load(str(path))


def field_specs() -> list[dict[str, Any]]:
    """字段清单（字段名 / 类型 / 必填 / 空值约定）。"""

    specs = record_schema().get("fields")
    if not isinstance(specs, list) or not specs:
        raise ValueError("契约文件缺 fields 段")
    return [dict(item) for item in specs]


def field_names() -> list[str]:
    return [str(item["name"]) for item in field_specs()]


def content_fields() -> list[str]:
    """参与逐字段对拍的字段（载体相关的字段不在其中）。"""

    fields = record_schema().get("content_fields")
    if not isinstance(fields, list) or not fields:
        raise ValueError("契约文件缺 content_fields 段")
    return [str(item) for item in fields]


def carrier_fields() -> list[str]:
    fields = record_schema().get("carrier_fields")
    return [str(item) for item in fields] if isinstance(fields, list) else []


def route_specs() -> dict[str, Any]:
    routes = record_schema().get("routes")
    if not isinstance(routes, dict) or not routes:
        raise ValueError("契约文件缺 routes 段")
    return {str(key): dict(value) for key, value in routes.items()}


# ---------------------------------------------------------------------------
# 逐字段对拍
# ---------------------------------------------------------------------------


def _normalize_value(value: Any) -> Any:
    """把值压成可逐字段比较的形态。

    * ``datetime`` → ISO 字符串（``T`` 分隔）
    * ``date`` → ISO 日期字符串
    * ``list`` / ``tuple`` → 列表（元素逐个规范化，**顺序保留**）
    * ``dict`` → 按键排序的 ``(键, 值)`` 列表（顺序不敏感，内容敏感）
    * ``float`` 与「看起来是数字的字符串」→ 一律转 float（避免
      ``38.2``（数据库 REAL）与 ``"38.2"``（CSV 文本）被判成不一致）
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, Mapping):
        return [(str(key), _normalize_value(value[key])) for key in sorted(value, key=str)]
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    return value


def compare_values(left: Any, right: Any) -> bool:
    """两个值是否逐字段相等（含列表顺序）。"""

    return _normalize_value(left) == _normalize_value(right)


def compare_records(
    left: Any,
    right: Any,
    *,
    fields: Sequence[str] | None = None,
) -> list[str]:
    """比对两条 ``CaseRecord``，返回差异字段路径清单（空清单 = 逐字段相等）。

    默认比 :func:`content_fields`（载体相关字段不比：来源清单各路写法不同，
    比了没有意义）。差异路径写成 ``字段`` 或 ``字段[下标]``，便于直接指到
    「哪一组的第几条对不上」。
    """

    names = list(fields) if fields is not None else content_fields()
    diffs: list[str] = []
    for name in names:
        left_value = getattr(left, name, None)
        right_value = getattr(right, name, None)
        if compare_values(left_value, right_value):
            continue
        diffs.extend(_diff_paths(name, left_value, right_value))
    return diffs


def _diff_paths(prefix: str, left: Any, right: Any) -> list[str]:
    """列出两条值不同的路径（列表按下标逐条比，字典按键比）。"""

    left_norm = _normalize_value(left)
    right_norm = _normalize_value(right)
    if left_norm == right_norm:
        return []
    if isinstance(left_norm, list) and isinstance(right_norm, list):
        if len(left_norm) != len(right_norm):
            return [f"{prefix}[长度 {len(left_norm)}≠{len(right_norm)}]"]
        paths: list[str] = []
        for index, (left_item, right_item) in enumerate(zip(left_norm, right_norm)):
            if left_item != right_item:
                paths.extend(_diff_paths(f"{prefix}[{index}]", left_item, right_item))
        return paths or [prefix]
    return [prefix]


# ---------------------------------------------------------------------------
# 类型与空值约定校验
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SchemaViolation:
    """一条契约违例。"""

    field: str
    problem: str

    def __str__(self) -> str:  # pragma: no cover - 仅用于报错展示
        return f"{self.field}：{self.problem}"


def _type_ok(value: Any, type_text: str) -> bool:
    """按契约里的类型文字校验一个值。

    * ``X|null`` → 允许 ``None``
    * ``list[...]`` → 允许 ``list`` 与 ``tuple``（内部结构里序列都用 tuple）
    """

    nullable = type_text.endswith("|null")
    base = type_text[: -len("|null")] if nullable else type_text
    if nullable and value is None:
        return True
    if base in ("string", ""):
        return isinstance(value, str)
    if base == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if base == "date":
        return value is None or hasattr(value, "isoformat")
    if base == "datetime":
        return value is None or hasattr(value, "isoformat")
    if base.startswith("list"):
        return isinstance(value, (list, tuple))
    return True


def validate_record(record: Any, *, specs: Sequence[Mapping[str, Any]] | None = None) -> list[SchemaViolation]:
    """按契约检查一条记录，返回违例清单（空 = 合规）。"""

    violations: list[SchemaViolation] = []
    items = list(specs) if specs is not None else field_specs()
    for spec in items:
        name = str(spec.get("name", ""))
        if not name:
            continue
        value = getattr(record, name, None)
        type_text = str(spec.get("type", ""))
        if not _type_ok(value, type_text):
            violations.append(
                SchemaViolation(name, f"类型应为 {type_text}，实际 {type(value).__name__}")
            )
        if spec.get("required") and value in (None, ""):
            violations.append(SchemaViolation(name, "必填字段为空"))
        item_keys = spec.get("item_keys")
        if item_keys and isinstance(value, list):
            for index, item in enumerate(value):
                if not isinstance(item, Mapping):
                    violations.append(SchemaViolation(f"{name}[{index}]", "条目必须是对象"))
                    continue
                extra = sorted(set(item) - set(item_keys))
                if extra:
                    violations.append(
                        SchemaViolation(f"{name}[{index}]", f"出现契约外的键：{'、'.join(extra)}")
                    )
    return violations
