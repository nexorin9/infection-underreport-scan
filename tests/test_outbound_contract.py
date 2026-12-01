"""上报写回的字段契约与出站纪律（任务 id 14）。

这一组用例钉死的是**发出去的那份东西**：

* body 的字段名 / 类型 / 必填**逐条**比对 ``outbound/field_contract.json``
  （契约是 spec.md「上报字段规范」表的机读镜像，两处不许各写一份）；
* 值域与产品内部检查器的值域一致（切口类型 4 值、关系 4 值、疾病转归 5 值、
  风险因素 9 值 —— 同一个标准不能有两个口径）；
* WS 670 扩展字段**不出现**在请求体里（正文不在资产层，严禁臆造字段名）；
* 姓名不出现在请求体里（产出件脱敏纪律）；
* ``Authorization: Bearer`` 与 ``Idempotency-Key`` 两个头都在；
* **未经医师确认的候选一个字节都不发**（出站请求数保持 0）；
* 字段不合契约 → 拒绝外发；401 / 429 / 5xx / 超时 / 坏响应各归各的错误码。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fixtures.report_samples import (
    CASE_KEY,
    PERIOD,
    RULE_VERSION,
    sample_case,
    sample_candidate,
)
from fixtures.stub_report_server import DEFAULT_TOKEN, StubReportServer
from infection_scan.checkers.diagnosis import INFECTION_RELATION_VALUES
from infection_scan.checkers.operation import INCISION_TYPE_VALUES
from infection_scan.config import Config
from infection_scan.outbound.client import (
    ReportCase,
    ReportClient,
    ReportClientError,
    ReportErrorCode,
    build_body,
    load_contract,
    validate_body,
)

CONTRACT = load_contract()


# ---------------------------------------------------------------------------
# 契约本身
# ---------------------------------------------------------------------------


def test_contract_shape_is_complete():
    """契约文件结构齐备：字段名 / 类型 / 必填 / 依据条款号逐条都有。"""

    fields = CONTRACT["fields"]
    assert len(fields) == 25
    names = [item["name"] for item in fields]
    assert len(set(names)) == len(names), "契约里有重名字段"
    for spec in fields:
        assert spec["type"], f"{spec['name']} 缺类型"
        assert isinstance(spec["required"], bool), f"{spec['name']} 缺必填标记"
        assert spec.get("basis"), f"{spec['name']} 缺依据条款号"
        assert spec.get("standard_field"), f"{spec['name']} 缺标准字段名"
    assert CONTRACT["field_order"] == names, "field_order 与 fields 顺序不一致"


def test_contract_endpoint_and_headers_match_spec():
    """端点、两个头、幂等键格式与 spec.md 上报字段规范一致。"""

    endpoint = CONTRACT["endpoint"]
    assert endpoint["method"] == "POST"
    assert endpoint["path"] == "/api/v1/infection-cases"
    assert endpoint["base_url_env"] == "INFECTION_REPORT_BASE_URL"
    assert endpoint["token_env"] == "INFECTION_REPORT_TOKEN"
    assert "Bearer" in CONTRACT["headers"]["authorization"]
    assert CONTRACT["headers"]["idempotency_format"] == "{case_key}|{period}|{rule_version}"


def test_contract_enum_domains_match_internal_checkers():
    """契约里的值域与判定内核的值域是同一套（同一个标准不能有两个口径）。"""

    enums = CONTRACT["enums"]
    assert tuple(enums["incision_type"]) == tuple(INCISION_TYPE_VALUES)
    assert tuple(enums["infection_relation"]) == tuple(INFECTION_RELATION_VALUES)
    assert len(enums["disease_outcome"]) == 5
    assert len(enums["risk_factors"]) == 9


def test_ws670_is_external_reference_placeholder_not_in_body():
    """WS 670 只作外部规范占位，字段名不臆造、也不进请求体。"""

    refs = CONTRACT["external_references"]
    assert len(refs) == 1
    assert refs[0]["status"] == "external_reference_placeholder"
    assert refs[0]["sent_in_body"] is False
    assert "WS 670" in refs[0]["note"]

    body = build_body(sample_case()).body
    assert not any("670" in key.lower() for key in body)
    assert "ws670_extension_fields" not in body


def test_excluded_fields_are_not_sent():
    """姓名按脱敏纪律不进请求体（契约里显式列为 excluded）。"""

    excluded = {item["name"] for item in CONTRACT["excluded_fields"]}
    assert "patient_name" in excluded
    body = build_body(sample_case()).body
    assert "patient_name" not in body
    assert not any("姓名" in key for key in body)


# ---------------------------------------------------------------------------
# body 构造与契约校验
# ---------------------------------------------------------------------------


def test_body_field_names_match_contract_exactly():
    """body 的字段名与契约**逐条**相等（不多不少；床号按口径豁免）。"""

    built = build_body(sample_case())
    expected = [name for name in CONTRACT["field_order"] if name not in built.waived]
    assert list(built.body.keys()) == expected
    assert set(built.body.keys()) == {
        spec["name"] for spec in CONTRACT["fields"] if spec["name"] not in built.waived
    }


def test_body_field_types_match_contract():
    """body 每个字段的类型符合契约声明。"""

    built = build_body(sample_case())
    problems = validate_body(built.body, CONTRACT)
    assert problems == []
    for spec in CONTRACT["fields"]:
        if spec["name"] in built.waived:
            continue
        value = built.body[spec["name"]]
        if spec["type"] == "array":
            assert isinstance(value, list), spec["name"]
        elif spec["type"] == "integer":
            assert isinstance(value, int) and not isinstance(value, bool), spec["name"]
        elif spec["type"] == "decimal":
            assert isinstance(value, (int, float)), spec["name"]
        elif spec["type"] == "date":
            assert isinstance(value, str) and len(value) == 10, spec["name"]
        else:
            assert isinstance(value, str), spec["name"]


def test_required_fields_are_present():
    """必填字段齐备（契约里 required=true 的都在 body 里）。"""

    built = build_body(sample_case())
    for spec in CONTRACT["fields"]:
        if spec.get("required") and spec["name"] not in built.waived:
            assert spec["name"] in built.body, spec["name"]


def test_body_contains_no_pii():
    """请求体不带姓名 / 身份证（产出件脱敏纪律在出站侧同样成立）。"""

    body = build_body(sample_case()).body
    for key in body:
        assert "姓名" not in key
        assert "身份证" not in key
    # 住院号按标准 A.2.1 是必填的（不是可识别明细）→ 必须带
    assert body["inpatient_no"]


def test_missing_required_field_is_refused_before_sending():
    """必填字段缺项 → 拒绝外发（替身收到 0 个请求）。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case(dept_code=""))
        assert excinfo.value.code == ReportErrorCode.REPORT_FIELD_MISSING
        assert stub.requests == []


def test_field_type_mismatch_is_refused():
    """类型不符 → 拒绝外发，不做隐式转换。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case(age="六十七"))
        assert excinfo.value.code == ReportErrorCode.REPORT_FIELD_TYPE_INVALID
        assert stub.requests == []


def test_enum_out_of_domain_is_refused():
    """取值越出标准值域 → 拒绝外发（不替院感科归类）。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case(incision_type="Ⅱ类切口"))
        assert excinfo.value.code == ReportErrorCode.REPORT_FIELD_ENUM_OUT_OF_DOMAIN
        assert stub.requests == []


def test_undetermined_risk_factors_are_refused():
    """风险因素「无」与「未记录」不可区分 → 拒绝写回，不按「无」采信。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case(risk_factors=None))
        assert excinfo.value.code == ReportErrorCode.REPORT_FIELD_UNDETERMINED
        assert stub.requests == []

        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case(risk_factors=[]))
        assert excinfo.value.code == ReportErrorCode.REPORT_FIELD_UNDETERMINED
        assert stub.requests == []


def test_invalid_bed_no_policy_is_refused():
    """脱敏口径取值非法 → 拒绝外发。"""

    with StubReportServer() as stub:
        client = ReportClient(
            base_url=stub.base_url, token=DEFAULT_TOKEN, bed_no_policy="明文"
        )
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_POLICY_INVALID
        assert stub.requests == []


# ---------------------------------------------------------------------------
# 床号脱敏口径
# ---------------------------------------------------------------------------


def test_bed_no_policy_omit_keeps_bed_out_and_records_waiver():
    """默认口径 omit：床号不进 body，但豁免事实要被记下来（可审计）。"""

    built = build_body(sample_case(), bed_no_policy="omit")
    assert "bed_no" not in built.body
    assert built.waived == ("bed_no",)


def test_bed_no_policy_raw_and_masked():
    """raw 原样带出、masked 掩码带出。"""

    raw = build_body(sample_case(), bed_no_policy="raw")
    assert raw.body["bed_no"] == "12床"
    assert raw.waived == ()

    masked = build_body(sample_case(), bed_no_policy="masked")
    assert masked.body["bed_no"] == "**床"
    assert masked.waived == ()


# ---------------------------------------------------------------------------
# 出站纪律：头、幂等键、状态闸门
# ---------------------------------------------------------------------------


def test_request_carries_bearer_and_idempotency_key():
    """两个头都在：Bearer 凭据 + 幂等键（键就是三段拼的）。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        receipt = client.submit(sample_candidate(), sample_case())

        assert receipt.startswith("RCPT-")
        assert len(stub.requests) == 1
        headers = stub.headers_of(0)
        assert headers["authorization"] == f"Bearer {DEFAULT_TOKEN}"
        assert headers["idempotency-key"] == f"{CASE_KEY}|{PERIOD}|{RULE_VERSION}"
        assert headers["content-type"] == "application/json"
        assert stub.requests[0]["path"] == "/api/v1/infection-cases"


@pytest.mark.parametrize("status", ["draft", "pending", "rejected", "withdrawn", "returned"])
def test_non_confirmed_candidate_is_never_sent(status):
    """非 confirmed 的候选一个字节都不发（出站请求数保持 0）。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(status=status), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_STATUS_NOT_CONFIRMED
        assert stub.requests == []


def test_missing_credentials_refuse_to_send():
    """缺凭据 → 拒绝外发，且**不**落到任何默认端点。"""

    config = Config.from_env({})
    with pytest.raises(ReportClientError) as excinfo:
        ReportClient.from_config(config)
    assert excinfo.value.code == ReportErrorCode.REPORT_CREDENTIAL_MISSING

    client = ReportClient(base_url="", token="")
    with pytest.raises(ReportClientError) as excinfo:
        client.submit(sample_candidate(), sample_case())
    assert excinfo.value.code == ReportErrorCode.REPORT_CREDENTIAL_MISSING


def test_idempotency_key_mismatch_is_refused():
    """候选记的幂等键与三段对不上 → 拒绝外发。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(
                sample_candidate(idempotency_key="别的键"), sample_case()
            )
        assert excinfo.value.code == ReportErrorCode.REPORT_IDEMPOTENCY_KEY_MISMATCH
        assert stub.requests == []


def test_invalid_period_is_refused():
    """监测月份格式非法 → 拒绝外发。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(period="2026-2"), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_PERIOD_INVALID
        assert stub.requests == []


# ---------------------------------------------------------------------------
# 失败路径：错误码稳定、可重投标记正确
# ---------------------------------------------------------------------------


def test_401_is_not_retryable():
    """401 → token 过期，不重试（重试只会拿到同样的错误）。"""

    with StubReportServer(token="别的token") as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_TOKEN_EXPIRED
        assert excinfo.value.retryable is False


def test_429_is_retryable():
    """429 → 限流，可重试。"""

    with StubReportServer(fail_status=429) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_RATE_LIMITED
        assert excinfo.value.retryable is True


def test_500_is_retryable():
    """5xx → 服务端报错，可重试。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_SERVER_ERROR
        assert excinfo.value.retryable is True


def test_400_is_not_retryable():
    """其他 4xx → 不重试。"""

    with StubReportServer(fail_status=400) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_BAD_STATUS
        assert excinfo.value.retryable is False


def test_bad_json_response_is_not_treated_as_success():
    """响应体不是 JSON → 报 BAD_RESPONSE，不把「发出去了」当成功。"""

    with StubReportServer(bad_json=True) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_BAD_RESPONSE


def test_missing_receipt_is_not_treated_as_success():
    """响应里没有回执号 → 不算已上报。"""

    with StubReportServer(missing_receipt=True) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_RECEIPT_MISSING


def test_timeout_is_retryable():
    """超时 → 可重试（退避重试循环由 id 41 落地）。"""

    with StubReportServer(slow_seconds=2.0) as stub:
        client = ReportClient(
            base_url=stub.base_url, token=DEFAULT_TOKEN, timeout_s=0.3
        )
        with pytest.raises(ReportClientError) as excinfo:
            client.submit(sample_candidate(), sample_case())
        assert excinfo.value.code == ReportErrorCode.REPORT_TIMEOUT
        assert excinfo.value.retryable is True


class _UnreachableTransport:
    """传输层替身：连不上时抛 ``ConnectionError``。

    说明：本构建沙箱里「连一个没人监听的本地端口」会被网络过滤器拦成**超时**
    而不是「连接被拒」，所以「连不上」这条路径用传输层替身来跑；超时那条
    路径（:func:`test_timeout_is_retryable`）走的是真 HTTP 真超时。
    """

    def post_json(self, url, *, headers, body, timeout_s):  # noqa: ANN001 - 协议实现
        raise ConnectionError("无法连接院感监测系统：对端拒绝连接")


def test_unreachable_is_retryable():
    """连不上 → 可重投。"""

    client = ReportClient(
        base_url="http://127.0.0.1:1",
        token=DEFAULT_TOKEN,
        transport=_UnreachableTransport(),
    )
    with pytest.raises(ReportClientError) as excinfo:
        client.submit(sample_candidate(), sample_case())
    assert excinfo.value.code == ReportErrorCode.REPORT_UNREACHABLE
    assert excinfo.value.retryable is True


def test_contract_file_is_the_single_source():
    """契约文件随包分发（读得到、解析得出、字段清单完整）。"""

    contract_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "infection_scan"
        / "outbound"
        / "field_contract.json"
    )
    payload = json.loads(contract_path.read_text(encoding="utf-8"))
    assert payload["contract_version"] == "v1"
    assert len(payload["fields"]) == 25
    assert payload["response"]["receipt_field"] == "receipt_no"
