"""三路取数的**一致性对拍**：同一份样例走三条路，产出逐字段相等的 ``CaseRecord``。

这是 spec.md「取数形态清单」里的硬要求：*同一份样例走三条路，产出 CaseRecord
逐字段相等*。本轮把它落成机器可查的断言：

* 样例：``tests/samples/视图导出快照/`` 里**同一批 60 例**脱敏病例，
  按三种载体物化（见 :mod:`fixtures.conformance_sample`）——
  只读 SQL 视图 / 检验科文件投递 / 集成平台 REST；
* 比对：按 ``(病例主键, 标本号, 病原体)`` 对齐后**逐字段**比 —— 含
  ``diagnosis`` / ``operation`` / ``antibiotic_order`` / ``temperature``
  四组列表的**顺序与内容**；
* 字段清单：``tests/fixtures/case_record_schema.json``（三路 adapter 与本测试
  共用的机读契约，见 :mod:`infection_scan.ingest.record_schema`）。

对拍不是「差不多就行」：差一个字段、少一条药敏、把「未取到」写成「取到但为空」，
本测试都会红 —— 因为四值判定里，「未取到」判不可判、「取到但为空」判缺失，
两者结论相反。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fixtures import conformance_sample as cs
from fixtures.stub_api import DEFAULT_TOKEN, StubApiServer
from fixtures.stub_db import stub_dsn

from infection_scan.config import Config
from infection_scan.ingest.api_adapter import ApiAdapter
from infection_scan.ingest.db_adapter import DbAdapter
from infection_scan.ingest.file_adapter import FileAdapter
from infection_scan.ingest.normalize import PII_KEY_TOKENS
from infection_scan.ingest.record_schema import (
    compare_records,
    content_fields,
    field_specs,
    record_schema,
    route_specs,
    validate_record,
)

SECRET = "conformance-case-key-secret"
STUB_CASES = 60  # 视图导出快照里的脱敏病例数


def _config(**overrides) -> Config:
    return Config(case_key_secret=SECRET, **overrides)


@pytest.fixture(scope="module")
def db_records(tmp_path_factory):
    """只读 SQL 视图路（sqlite 替身库）。"""

    db_path = cs.build_db(tmp_path_factory.mktemp("conformance-db") / "stub.sqlite3")
    config = _config(
        lis_db_dsn=stub_dsn(db_path),
        lis_db_user="infection_readonly",
        lis_db_password="not-a-real-password",
        his_db_dsn=stub_dsn(db_path),
        his_db_user="infection_readonly",
        his_db_password="not-a-real-password",
    )
    result = DbAdapter(config).read()
    assert result.issues == [], f"替身库读取不该有失败：{result.issues}"
    return result.records


@pytest.fixture(scope="module")
def file_records(tmp_path_factory):
    """文件投递路（培养回报 xlsx + 四份上下文导出 csv）。"""

    inbox = cs.build_file_delivery(tmp_path_factory.mktemp("conformance-inbox"))
    result = FileAdapter(_config(), inbox_dir=inbox).read()
    assert result.issues == [], f"投递目录读取不该有失败：{result.issues}"
    return result.records


@pytest.fixture(scope="module")
def api_records():
    """集成平台 REST 路（本地真 HTTP 协议替身）。"""

    items = cs.api_items()
    with StubApiServer(items, page_size=50, token=DEFAULT_TOKEN) as stub:
        result = ApiAdapter(
            _config(lis_base_url=stub.base_url, lis_token=DEFAULT_TOKEN)
        ).read()
    assert result.issues == [], f"接口读取不该有失败：{result.issues}"
    return result.records


# ---------------------------------------------------------------------------
# 三路逐字段相等
# ---------------------------------------------------------------------------


def test_three_routes_produce_the_same_number_of_records(
    db_records, file_records, api_records
):
    """三路读出的病例事实条数一致（同一批 60 例）。"""

    assert len(db_records) == STUB_CASES
    assert len(file_records) == STUB_CASES
    assert len(api_records) == STUB_CASES


def test_three_routes_agree_on_record_keys(db_records, file_records, api_records):
    """三路的记录集合（病例 + 标本 + 病原体）完全一致。"""

    db_keys = set(cs.index_records(db_records))
    file_keys = set(cs.index_records(file_records))
    api_keys = set(cs.index_records(api_records))

    assert db_keys == file_keys
    assert db_keys == api_keys


def test_db_and_file_routes_are_field_by_field_equal(db_records, file_records):
    """只读视图路与文件投递路逐字段相等（含上下文四组列表的顺序与内容）。"""

    db_index = cs.index_records(db_records)
    file_index = cs.index_records(file_records)
    diffs: list[str] = []
    for key, record in db_index.items():
        diffs.extend(
            f"{key}: {path}" for path in compare_records(record, file_index[key])
        )
    assert diffs == [], "三路逐字段对拍发现差异：\n" + "\n".join(diffs[:40])


def test_db_and_api_routes_are_field_by_field_equal(db_records, api_records):
    """只读视图路与集成平台路逐字段相等（含上下文四组列表的顺序与内容）。"""

    db_index = cs.index_records(db_records)
    api_index = cs.index_records(api_records)
    diffs: list[str] = []
    for key, record in db_index.items():
        diffs.extend(
            f"{key}: {path}" for path in compare_records(record, api_index[key])
        )
    assert diffs == [], "三路逐字段对拍发现差异：\n" + "\n".join(diffs[:40])


def test_context_four_groups_carry_order_and_content(db_records, file_records):
    """上下文四组（诊断 / 手术 / 抗菌药物 / 体温）顺序与内容逐条相等。

    这一条单独拎出来断言：对拍最容易漏的就是「集合一样、顺序不一样」——
    界面按顺序渲染证据卡、判定层按顺序比对来源，顺序错了没人会发现。
    """

    db_index = cs.index_records(db_records)
    file_index = cs.index_records(file_records)
    checked = {"diagnosis": 0, "operation": 0, "antibiotic_order": 0, "temperature": 0}
    for key, record in db_index.items():
        other = file_index[key]
        for name in checked:
            left = getattr(record, name)
            right = getattr(other, name)
            assert left == right, f"{key} 的 {name} 不一致：{left} ≠ {right}"
            if left:
                checked[name] += 1
    # 样例里四组事实都得有内容，否则「相等」是空对空
    assert all(count > 0 for count in checked.values()), checked


def test_context_sources_are_not_silently_dropped(db_records):
    """上下文四组必须是「取到了」（非空集合），不能是「未取到」（None）。

    「未取到」判不可判、「取到但为空」判缺失 —— 两者结论相反，对拍必须
    把这个区别卡死。
    """

    for record in db_records:
        for name in ("diagnosis", "operation", "antibiotic_order", "temperature"):
            assert getattr(record, name) is not None, (
                f"{record.case_key} 的 {name} 是 None（未取到），"
                "但替身库里五张视图都取到了数据"
            )


def test_temperature_value_is_canonical_across_routes(db_records, file_records, api_records):
    """体温值三路同形（都是数值，不是一个给 38.2 一个给 '38.2'）。"""

    for records in (db_records, file_records, api_records):
        for record in records:
            for entry in record.temperature or []:
                assert isinstance(entry["value"], float), (
                    f"{record.case_key} 体温值类型应为 float，实际 {type(entry['value'])}"
                )


def test_records_carry_no_pii(db_records, file_records, api_records):
    """三路产出件都不含姓名 / 床号 / 身份证等可识别明细。"""

    for records in (db_records, file_records, api_records):
        for record in records:
            payload = {
                "case_key": record.case_key,
                "dept_code": record.dept_code,
                "dept_name": record.dept_name,
                "specimen_no": record.specimen_no,
                "pathogen_name": record.pathogen_name,
                "diagnosis": record.diagnosis,
                "operation": record.operation,
                "antibiotic_order": record.antibiotic_order,
                "temperature": record.temperature,
            }
            for token in PII_KEY_TOKENS:
                assert token not in str(payload), f"产出件出现可识别字段：{token}"


# ---------------------------------------------------------------------------
# 机读契约（字段清单）与三路共用
# ---------------------------------------------------------------------------


def test_machine_readable_schema_covers_case_record_fields():
    """字段清单覆盖 CaseRecord 的全部字段，且内容字段与载体字段不重叠。"""

    specs = field_specs()
    names = [str(spec["name"]) for spec in specs]
    assert len(names) == len(set(names)), "字段清单里有重名字段"
    for spec in specs:
        assert spec.get("type"), f"字段 {spec.get('name')} 缺类型"
        assert spec.get("null_convention"), f"字段 {spec.get('name')} 缺空值约定"

    content = content_fields()
    carrier = [str(item) for item in record_schema().get("carrier_fields", [])]
    assert set(content) & set(carrier) == set(), "内容字段与载体字段不应重叠"
    assert set(content) <= set(names)
    assert set(carrier) <= set(names)


def test_schema_fixture_and_packaged_copy_are_the_same_file():
    """tests/fixtures 下的清单与随包副本是同一份（不允许各写各的）。"""

    fixture = Path(__file__).resolve().parent / "fixtures" / "case_record_schema.json"
    packaged = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "infection_scan"
        / "ingest"
        / "case_record_schema.json"
    )
    assert fixture.exists(), f"缺少一致性字段清单：{fixture}"
    assert packaged.exists()
    assert fixture.read_text(encoding="utf-8") == packaged.read_text(encoding="utf-8")


def test_three_adapters_share_the_same_field_list():
    """三路 adapter 的期望列都登记在清单里（不各写各的）。"""

    routes = route_specs()
    assert set(routes) == {"db", "file", "api"}

    from infection_scan.ingest.db_adapter import LIS_CULTURE_VIEW, VIEW_SPECS
    from infection_scan.ingest.file_adapter import EXPECTED_DELIVERY_COLUMNS

    for spec in VIEW_SPECS:
        registered = next(
            view for view in routes["db"]["views"] if view["name"] == spec.name
        )
        assert tuple(registered["required_columns"]) == spec.expected_columns, (
            f"{spec.name} 的期望列与清单不一致"
        )
    assert tuple(routes["file"]["delivery_columns"]) == EXPECTED_DELIVERY_COLUMNS
    assert tuple(routes["file"]["delivery_columns"]) == LIS_CULTURE_VIEW.expected_columns

    # 上下文四组的载体期望列也登记在清单里（文件路按列名判型）
    file_kinds = {item["kind"] for item in routes["file"]["context_files"]}
    db_kinds = {view["kind"] for view in routes["db"]["views"]} - {"culture"}
    assert file_kinds == db_kinds == {"diagnosis", "operation", "antibiotic", "temperature"}


def test_records_conform_to_the_declared_schema(db_records, file_records, api_records):
    """三路记录都符合清单声明的类型与键集。"""

    for records in (db_records, file_records, api_records):
        for record in records:
            violations = validate_record(record)
            assert violations == [], [str(item) for item in violations]
