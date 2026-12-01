"""产出件脱敏审计：步骤账全表扫描 + 产出件 PII 扫描器 + 病例主键脱敏复核。

**这一层在钉什么**：步骤账是**审计件**——它会被长期留存、被翻出来回答
「当时是怎么判的」。留存的件一旦混进姓名 / 床号 / 身份证，就等于把一份
患者可识别明细散落到了整个系统里，而且事后没人说得清它散到了哪些副本。

因此本文件分三段钉死：

**一至三段（步骤账）** —— 对步骤账做**全表扫描**：

1. **步骤账只落脱敏 ``case_key``** —— 形态是 ``<16 位十六进制>#<住院次数>``
   （HMAC 派生），**不含**姓名 / 床号 / 身份证 / 原始住院号，且不可反解；
2. **表内任何单元格里都不得出现**姓名 / 床号 / 身份证的**字段名**与**取值**；
3. **落盘件同样干净** —— JSONL 写盘再读回，扫描结论一致（内存干净不等于
   文件干净）；
4. **异常摘要不含凭据** —— 连接串 / 口令 / token 不进账（信息科排障要的是
   「哪个视图第几行」，不是口令）。

**四段（产出件扫描器）** —— 步骤账只是一份件；台账导出、逐例清单、周报、
待人工处理清单、运行日志都要交出去。本文件对**全部产出件**跑一遍
``scan_pii.py``：按**字段名口径**（键名 / 表头）与**值形态口径**
（18 位身份证样式 / 11 位手机号样式）两种口径扫，并复核产出件里的
``case_key`` 全部是脱敏形态。扫描器本身也要被验：**注入含 PII 的样例，
它必须命中** —— 否则「0 命中」只是因为扫描器什么都没查。

**五段（不可反解）** —— 产出件里的 ``case_key`` 确实能用
``HMAC(住院号, 密钥)`` 复算出来，原始住院号**不在**任何产出件里，且没有
密钥就复现不出来（换密钥结果完全不同；不用密钥的裸摘要也对不上）。

其余产出件（判定行、待人工处理清单、上报 body）的脱敏各有其专属测试
（``test_entity_binding.py`` 等），本文件只管步骤账与产出件扫描这两件事。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from infection_scan.audit import (
    DEFAULT_DENYLIST_PATH,
    canonical_case_key,
    load_denylist,
    mask_value,
    scan_file,
    scan_targets,
    summarize_findings,
)
from infection_scan.chain.runner import run_chain
from infection_scan.chain.steps import (
    REDACTED,
    StepLedger,
    record_chain_result,
)
from infection_scan.ingest.normalize import (
    DIAGNOSIS_VIEW,
    RawCaseContext,
    RawCultureRow,
    normalize_records,
)
from infection_scan.normalize import derive_case_key

SECRET = "unit-test-case-key-secret"

#: 可识别字段的**字段名**（中文按「含即命中」判定）
PII_KEY_TOKENS: tuple[str, ...] = ("姓名", "床号", "身份证", "证件号", "门诊号")

#: 可识别字段的**取值**（本文件构造的上下文里真实出现过的那几个）
PII_VALUES: tuple[str, ...] = ("张三", "李四", "12床", "310101199001011234")

#: 原始住院号（不可逆占位串）—— 步骤账里不得出现
RAW_INPATIENT_NO = "<INPATIENT_NO_0001>"

# ---------------------------------------------------------------------------
# 产出件扫描器的路径与语料常量
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DENYLIST_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "pii_denylist.json"
SCAN_SCRIPT = PROJECT_ROOT / "scripts" / "scan_pii.py"
CORPUS_FACTS = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"

#: 语料侧的派生密钥（与 scripts/gen_corpus.py 同源；仅用于本仓库的脱敏占位号，
#: 与生产 $CASE_KEY_SECRET 无关）
CORPUS_CASE_KEY_SECRET = "corpus-dev-only-case-key-secret"


def _row(
    *,
    specimen_no: str = "<SPECIMEN_NO_0001>",
    pathogen: str = "铜绿假单胞菌",
    inpatient_no: str = RAW_INPATIENT_NO,
    inpatient_times: int | None = 1,
) -> RawCultureRow:
    return RawCultureRow(
        specimen_no=specimen_no,
        pathogen_name=pathogen,
        specimen_type="痰液",
        drug_name="头孢曲松",
        susceptibility_result="敏感",
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        inpatient_no=inpatient_no,
        inpatient_times=inpatient_times,
        row_number=2,
    )


def _record_with_pii_context():
    """构造一条**上下文事实里带姓名 / 床号 / 身份证**的病例记录。

    这是院内真实情况的写照：HIS 诊断视图里往往同屏带出这些字段。本文件要
    证明的是：它们在归一化阶段就被剥掉，**步骤账里连一个影子都没有**。
    """

    context = RawCaseContext(
        diagnosis=[
            {
                "name": "肺部感染",
                "code": "J15.9",
                "dept": "0301",
                "姓名": "张三",
                "床号": "12床",
                "身份证": "310101199001011234",
            }
        ],
        source_views=(DIAGNOSIS_VIEW,),
    )
    result = normalize_records(
        [_row()],
        case_key_secret=SECRET,
        contexts={(RAW_INPATIENT_NO, 1): context},
    )
    assert result.records, "样例记录未生成"
    assert result.redacted_fields, "脱敏字段应被剥掉"
    return result.records[0]


def _ledger_blob(ledger: StepLedger) -> str:
    """把整个账序列化成一个字符串（供全文扫描）。"""

    return json.dumps(ledger.rows(), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 一、步骤账全表扫描
# ---------------------------------------------------------------------------


def test_步骤账全表无姓名床号身份证字段名():
    """扫全表：不得出现姓名 / 床号 / 身份证等字段名。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))

    blob = _ledger_blob(ledger)
    for token in PII_KEY_TOKENS:
        assert token not in blob, f"步骤账出现可识别字段名：{token}"


def test_步骤账全表无姓名床号身份证取值():
    """扫全表：不得出现姓名 / 床号 / 身份证的**取值**。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))

    blob = _ledger_blob(ledger)
    for value in PII_VALUES:
        assert value not in blob, f"步骤账出现可识别取值：{value}"


def test_步骤账无原始住院号():
    """原始住院号不可出现在步骤账里（只有 HMAC 派生的 case_key）。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))

    blob = _ledger_blob(ledger)
    assert RAW_INPATIENT_NO not in blob
    for entry in ledger.entries:
        assert entry.case_key.startswith("04e0") or "#" in entry.case_key
        assert RAW_INPATIENT_NO not in entry.case_key
        # case_key 形态：<16 位十六进制>#<住院次数>
        digest, _, times = entry.case_key.partition("#")
        assert len(digest) == 16
        assert all(char in "0123456789abcdef" for char in digest)
        assert times.isdigit()


def test_步骤账列名不含可识别字段():
    """账的列名本身不带姓名 / 床号 / 身份证。"""

    from infection_scan.chain.steps import STEP_LEDGER_COLUMNS

    for column in STEP_LEDGER_COLUMNS:
        for token in PII_KEY_TOKENS:
            assert token not in column


# ---------------------------------------------------------------------------
# 二、落盘件同样干净
# ---------------------------------------------------------------------------


def test_落盘JSONL同样无姓名床号身份证(tmp_path):
    """内存干净不等于文件干净 —— 落盘件要单独扫一遍。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))
    path = tmp_path / "steps.jsonl"
    ledger.append_jsonl(path)

    blob = path.read_text(encoding="utf-8")
    for token in PII_KEY_TOKENS:
        assert token not in blob
    for value in PII_VALUES:
        assert value not in blob
    assert RAW_INPATIENT_NO not in blob


def test_读回后仍无姓名床号身份证(tmp_path):
    """读回（重放 / 影响分析用）后的账也要干净。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))
    path = tmp_path / "steps.jsonl"
    ledger.append_jsonl(path)

    reloaded = StepLedger.load_jsonl(path)
    blob = _ledger_blob(reloaded)
    for token in PII_KEY_TOKENS:
        assert token not in blob
    for value in PII_VALUES:
        assert value not in blob


# ---------------------------------------------------------------------------
# 三、异常摘要不含凭据
# ---------------------------------------------------------------------------


def test_步骤账异常摘要不含连接串与口令():
    """异常摘要脱敏后才落账（连接串 / 口令 / token 一律不留）。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))

    entry = ledger.append(
        case_key=ledger.entries[0].case_key,
        element="培养",
        verdict="undetermined",
        basis_ref="WS/T 312—2023 附录 A.2.2@v2",
        source_views=("LIS_培养视图",),
        duration_ms=1.0,
        error=(
            "连不上只读视图 postgresql://lis:hunter2@10.0.0.8:5432/lis "
            "password=hunter2 token=abcdef123456"
        ),
        rule_version="v2",
    )

    assert "hunter2" not in entry.error
    assert "abcdef123456" not in entry.error
    assert "10.0.0.8" not in entry.error
    assert REDACTED in entry.error


def test_步骤账不落库连接串字面量():
    """产品代码里不得出现连接串字面量（凭据一律从环境变量读）。"""

    from pathlib import Path

    import infection_scan.chain.steps as steps_module

    source = Path(steps_module.__file__).read_text(encoding="utf-8")
    for literal in ("postgresql://", "mysql://", "oracle:thin:@", "password=", "token="):
        assert literal not in source, f"步骤账模块出现连接串 / 凭据字面量：{literal}"


@pytest.mark.parametrize("value", PII_VALUES)
def test_单个可识别取值都扫不到(value):
    """逐个取值复核（防止只扫了其中一两个）。"""

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(_record_with_pii_context()))
    assert value not in _ledger_blob(ledger)


# ---------------------------------------------------------------------------
# 四、产出件全量扫描（字段名口径 + 值形态口径）
# ---------------------------------------------------------------------------


def _denylist():
    return load_denylist()


def _artifact_targets() -> list[str]:
    """黑名单里登记的产出件目录（相对项目根）。"""

    return list(_denylist().artifact_targets)


def _scanned_files() -> list[Path]:
    """产出件目录下实际存在的文件（供「扫到了东西」的自证）。"""

    files: list[Path] = []
    for target in _artifact_targets():
        base = PROJECT_ROOT / target
        if not base.is_dir():
            continue
        files.extend(sorted(p for p in base.rglob("*") if p.is_file()))
    return files


def test_黑名单只有一份_测试与扫描器共用():
    """测试用的名单与扫描器用的名单是**同一份文件**（软链，不是副本）。"""

    assert DENYLIST_FIXTURE.is_file(), "tests/fixtures/pii_denylist.json 必须存在"
    assert DENYLIST_FIXTURE.is_symlink(), "它应当是指向随包那份的软链，不是第二份副本"
    assert DENYLIST_FIXTURE.resolve() == DEFAULT_DENYLIST_PATH.resolve()
    assert load_denylist(DENYLIST_FIXTURE).schema_version == load_denylist().schema_version


def test_黑名单同时声明两种口径():
    """黑名单同时声明**字段名口径**与**值形态口径**（只扫一种会漏）。"""

    denylist = _denylist()
    assert denylist.field_name_tokens, "字段名黑名单不能为空"
    for token in ("姓名", "床号", "身份证", "门诊号"):
        assert token in denylist.field_name_tokens
    codes = {code for code, _description, _pattern in denylist.value_patterns}
    assert "PII_VALUE_ID_CARD_18" in codes
    assert "PII_VALUE_PHONE_11" in codes
    assert denylist.case_key_canonical.pattern


def test_全部产出件零命中():
    """台账导出 / 步骤账 / 周报 / 逐例清单 / 待人工处理清单 / 日志：零命中。"""

    findings = scan_targets(_artifact_targets(), _denylist(), root=PROJECT_ROOT)
    assert findings == [], "产出件出现可识别明细：\n" + "\n".join(f.message for f in findings)


def test_扫描确实读到了产出件_防空跑():
    """扫描不是空跑：确实读到了产出件文件（防「0 命中」恒真）。

    **判据锚在随包发布的产出件上**（``reports/``：金标准矩阵 / 误判清单 /
    benchmark 报告 —— 这些随仓库一起发布，是「判得对」的唯一证据）。
    ``out/``、``data/``、``logs/`` 是运行时目录，发布前清理会删掉，干净检出的
    仓库里本来就不存在，拿它们当「扫到了东西」的凭据会让干净检出直接红。
    """

    files = _scanned_files()
    assert files, "产出件目录为空 —— 扫描器没有可扫的东西，结论不作数"

    reports = PROJECT_ROOT / "reports"
    assert reports.is_dir(), "reports/ 是随项目发布的产出件目录，必须存在"
    shipped = sorted(p for p in reports.rglob("*") if p.is_file())
    assert len(shipped) >= 9, f"随包产出件文件数偏少（{len(shipped)}），可能扫漏了目录"

    for name in ("gold-matrix.md", "gold-matrix.json", "gold-errors.md"):
        assert (reports / name).is_file(), f"随包产出件缺少 {name} —— 判定质量证据不得被清理"

    # 运行时目录存在时，一并纳入扫描（不因目录缺失而少扫）
    for target in ("out", "data", "logs"):
        base = PROJECT_ROOT / target
        if base.is_dir():
            assert any(p.is_file() for p in base.rglob("*")), f"{target}/ 存在却是空的"


def test_产出件里的case_key全是脱敏形态():
    """产出件里的 case_key 全部是脱敏形态（HMAC 派生 + 住院次数）。"""

    denylist = _denylist()
    seen = 0
    for path in _scanned_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for candidate in denylist.find_case_key_candidates(text):
            seen += 1
            assert canonical_case_key(candidate), (
                f"{path} 里的 case_key 不是脱敏形态：{candidate!r}"
            )
    assert seen > 0, "产出件里没找到任何 case_key —— 复核没有实际对象"


# ---------------------------------------------------------------------------
# 五、病例主键可复算但不可反解
# ---------------------------------------------------------------------------


def test_case_key可复算且不可反解():
    """case_key 能用 HMAC 复算；原始住院号不外泄；没有密钥就复现不出来。"""

    if not CORPUS_FACTS.is_file():
        pytest.skip("语料病例事实不在（由语料生成器产出）")

    first = json.loads(CORPUS_FACTS.read_text(encoding="utf-8").splitlines()[0])
    raw_no = str(first["input"]["inpatient_no"])
    times = int(first["input"]["inpatient_times"])
    expected_key = str(first["case_key"])

    # (a) 复算一致 → 产出件里的主键确实是 HMAC 派生的
    assert derive_case_key(raw_no, times, CORPUS_CASE_KEY_SECRET) == expected_key
    assert canonical_case_key(expected_key)

    # (b) 原始住院号不出现在任何产出件里
    for path in _scanned_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        assert raw_no not in text, f"{path} 里出现了原始住院号"

    # (c) 不用密钥的裸摘要对不上 → 密钥真的参与了派生
    naked = hashlib.sha256(raw_no.encode("utf-8")).hexdigest()[:16]
    assert naked != expected_key[:16]

    # (d) 换密钥结果完全不同（雪崩）→ 没有密钥不可反解
    other = derive_case_key(raw_no, times, "另一个密钥-仅用于对照")
    assert other != expected_key
    assert not any(
        expected_key[i : i + 8] == other[i : i + 8] for i in range(len(expected_key) - 8)
    ), "换密钥后主键仍有 8 位以上相同片段"


# ---------------------------------------------------------------------------
# 六、扫描器有效（不是恒真）
# ---------------------------------------------------------------------------


def test_扫描器命中_csv表头里的姓名(tmp_path):
    """字段名口径：CSV 表头出现「姓名」→ 命中。"""

    sample = tmp_path / "台账导出.csv"
    sample.write_text("case_key,姓名,性别\n135506d86c20daa2#1,张三,男\n", encoding="utf-8")
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert "PII_FIELD_NAME" in {finding.code for finding in findings}


def test_扫描器命中_json键里的床号(tmp_path):
    """字段名口径：JSON 键出现「床号」→ 命中。"""

    sample = tmp_path / "视图快照.json"
    sample.write_text(
        json.dumps([{"case_key": "135506d86c20daa2#1", "床号": "12床"}], ensure_ascii=False),
        encoding="utf-8",
    )
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert "PII_FIELD_NAME" in {finding.code for finding in findings}


def test_扫描器命中身份证与手机号值形态(tmp_path):
    """值形态口径：18 位身份证样式 / 11 位手机号样式 → 命中。"""

    sample = tmp_path / "上报回执.log"
    sample.write_text(
        "回执 2026-02-02 患者证件 110101199003078515 联系人 13812345678 已登记\n",
        encoding="utf-8",
    )
    findings = scan_file(sample, _denylist(), root=tmp_path)
    codes = {finding.code for finding in findings}
    assert "PII_VALUE_ID_CARD_18" in codes, [f.message for f in findings]
    assert "PII_VALUE_PHONE_11" in codes, [f.message for f in findings]


def test_扫描器命中标签值形态(tmp_path):
    """标签-值口径：文本里出现「姓名：张三」→ 命中。"""

    sample = tmp_path / "交接说明.md"
    sample.write_text("本批次病例：姓名：张三，住院号 000123。\n", encoding="utf-8")
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert "PII_LABEL_VALUE" in {finding.code for finding in findings}


def test_扫描器命中非脱敏形态的case_key(tmp_path):
    """病例主键形态复核：手写占位串混进产出件 → 命中。"""

    sample = tmp_path / "逐例清单.csv"
    sample.write_text(
        "case_key,status\n0002a1b2c3d4e5f6202602#1,confirmed\n", encoding="utf-8"
    )
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert "CASE_KEY_NOT_DESENSITIZED" in {finding.code for finding in findings}


def test_免责声明里提到字段名不算泄漏(tmp_path):
    """**反向**用例：报告里声明「不含姓名 / 床号 / 身份证」不算泄漏。

    审计口径太宽就会满屏误报，值班的人就不看了 —— 那等于没审。
    """

    sample = tmp_path / "口径说明.md"
    sample.write_text(
        "> 候选主键为 HMAC 派生值，不含姓名 / 床号 / 身份证 / 原始住院号。\n"
        "| 要素 | 说明 |\n|---|---|\n| 床号 | 不随上报带出 |\n",
        encoding="utf-8",
    )
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert findings == [], [f.message for f in findings]


def test_命中片段必须掩码(tmp_path):
    """命中片段必须掩码 —— 报告本身也是产出件，不能再抄一遍原值。"""

    sample = tmp_path / "上报回执.log"
    sample.write_text("证件 110101199003078515 已登记\n", encoding="utf-8")
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert findings
    for finding in findings:
        assert "110101199003078515" not in finding.snippet
        assert "110101" not in finding.snippet
        assert "*" in finding.snippet
    # 18 位值 → 首尾各留 2 位，中间 14 位掩码
    assert mask_value("110101199003078515") == "11" + "*" * 14 + "15"
    assert mask_value("110101199003078515") == "11**************15"


def test_二进制文件跳过而不是硬解(tmp_path):
    """二进制文件跳过而不是硬解（避免把图片字节猜成「身份证」）。"""

    sample = tmp_path / "截图.png"
    sample.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4)
    findings = scan_file(sample, _denylist(), root=tmp_path)
    assert findings == []


def test_命中按错误码汇总(tmp_path):
    """命中按错误码汇总（界面与 CI 按码归类，不解析文案）。"""

    sample = tmp_path / "上报回执.log"
    sample.write_text(
        "证件 110101199003078515 已登记；电话 13812345678；证件 110101199003078516\n",
        encoding="utf-8",
    )
    findings = scan_file(sample, _denylist(), root=tmp_path)
    summary = summarize_findings(findings)
    assert summary.get("PII_VALUE_ID_CARD_18", 0) >= 2
    assert summary.get("PII_VALUE_PHONE_11", 0) >= 1


# ---------------------------------------------------------------------------
# 七、命令行：命中即失败
# ---------------------------------------------------------------------------


def _run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCAN_SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )


def test_命令行干净时退出码为零(tmp_path):
    """干净目录 → 退出码 0。"""

    (tmp_path / "台账.csv").write_text(
        "case_key,verdict\n135506d86c20daa2#1,complete\n", encoding="utf-8"
    )
    result = _run_script("--targets", str(tmp_path), "--quiet")
    assert result.returncode == 0, result.stdout + result.stderr


def test_命令行命中时退出码非零(tmp_path):
    """命中 → 退出码非零，并打印「文件名 + 规则」。"""

    (tmp_path / "台账.csv").write_text(
        "case_key,姓名\n135506d86c20daa2#1,张三\n", encoding="utf-8"
    )
    result = _run_script("--targets", str(tmp_path))
    assert result.returncode != 0
    assert "PII_FIELD_NAME" in result.stdout
    assert "台账.csv" in result.stdout


def test_命令行机读输出(tmp_path):
    """``--json`` 给机读输出（CI 与看板读它）。"""

    (tmp_path / "台账.csv").write_text(
        "case_key,姓名\n135506d86c20daa2#1,张三\n", encoding="utf-8"
    )
    result = _run_script("--targets", str(tmp_path), "--json")
    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["summary"]
    assert payload["findings"][0]["file"].endswith("台账.csv")


def test_项目自身产出件命令行扫描干净():
    """项目自身的产出件从命令行扫也必须是干净的。"""

    result = _run_script("--quiet")
    assert result.returncode == 0, result.stdout + result.stderr


# ---------------------------------------------------------------------------
# 八、运维通道：``python -m infection_scan.cli audit``
# ---------------------------------------------------------------------------


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "infection_scan.cli", "audit", *args],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    )


def test_运维通道审计干净时退出码为零():
    """``cli audit`` 扫项目自身产出件 → 退出码 0。"""

    result = _run_cli("--targets", "reports")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 命中" in result.stdout


def test_运维通道审计命中时退出码非零并给建议():
    """命中 → 非零退出码 + 掩码片段 + 院方可执行的处理动作。"""

    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp) / "台账导出.csv"
        sample.write_text(
            "case_key,姓名\n135506d86c20daa2#1,张三\n", encoding="utf-8"
        )
        result = _run_cli("--targets", tmp)

    assert result.returncode != 0
    assert "PII_FIELD_NAME" in result.stdout
    assert "台账导出.csv" in result.stdout
    assert "姓名" in result.stdout, "命中片段要能让人定位到是哪一列"


def test_运维通道审计机读输出():
    """``cli audit --json`` 给机读输出（CI 与看板读它）。"""

    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp) / "回执.log"
        sample.write_text("证件 110101199003078515 已登记\n", encoding="utf-8")
        result = _run_cli("--targets", tmp, "--json")

    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["summary"].get("PII_VALUE_ID_CARD_18", 0) >= 1
    assert payload["findings"][0]["file"].endswith("回执.log")
    # 片段必须掩码
    assert "110101199003078515" not in result.stdout


# ---------------------------------------------------------------------------
# 九、日志侧与扫描器共用同一份黑名单（不两处各写一份）
# ---------------------------------------------------------------------------


def test_日志侧与扫描器共用同一份黑名单():
    """结构化日志的字段名黑名单与产出件扫描器**是同一份**。

    日志是**预防侧**（写盘前就干净），扫描器是**事后侧**（扫全部产出件）。
    两边各写一份清单，迟早会漂 —— 漂了就等于有一类明细从某一道闸门漏过去。
    """

    from infection_scan import logging as logging_module

    shared = logging_module._shared_denylist()
    assert shared is not None, "共享黑名单读不出来（日志侧只能退回本地名单）"
    assert shared.source_path == load_denylist().source_path, "两边必须读同一份文件"

    # 「手机号」只在共享名单里（日志侧本地名单没有这一条）→ 日志侧照样丢键
    assert "手机号" in shared.field_name_tokens
    assert "手机号" not in logging_module._PII_FIELD_NAMES
    cleaned = logging_module.scrub_mapping(
        {"手机号": "13800000000", "case_key": "135506d86c20daa2#1"}
    )
    assert "手机号" not in cleaned, "共享名单里的字段名没有被日志侧采用"
    assert cleaned["case_key"] == "135506d86c20daa2#1", "非 PII 字段不该被误丢"


def test_日志侧本地名单只加不减():
    """日志侧在共享名单之上**只多丢几个键**，不会比共享名单松。"""

    from infection_scan import logging as logging_module

    shared = logging_module._shared_denylist()
    for token in shared.field_name_tokens:
        cleaned = logging_module.scrub_mapping({token: "x"})
        assert token not in cleaned, f"共享名单里的字段名没被日志侧采用：{token}"
