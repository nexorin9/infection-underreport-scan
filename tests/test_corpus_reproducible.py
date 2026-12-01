"""语料生成器的可复现性、断网降级与规模门槛。

三件事必须成立，否则语料不能当金标准的输入用：

1. **同 seed → 逐字节一致**（含 xlsx：zip 时间戳与文档属性一并归一化）；
2. **零外网依赖**（断网守卫常驻；``--offline`` 显式声明断网意图）；
3. **规模达标**（主集 ≥400 例、脏记录 ≥60 条、压力集 ≥200 例 × 5 要素
   = ≥1000 次字段判定）。

另外断言**仓库里已落盘的语料与生成器当前产物一致** —— 语料夹具不会悄悄漂移。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = PROJECT_ROOT / "scripts" / "gen_corpus.py"

#: 语料侧固定派生密钥（与生成器同源，见 scripts/gen_corpus.py）
CORPUS_CASE_KEY_SECRET = "corpus-dev-only-case-key-secret"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_hashes(root: Path) -> dict[str, str]:
    """目录内所有文件的相对路径 → sha256。"""

    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[str(path.relative_to(root))] = _sha256(path)
    return result


def test_same_seed_produces_identical_bytes(tmp_path, run_generator) -> None:
    """同 seed 两次生成 → 每个文件逐字节一致。"""

    first_root, first_manifest = run_generator(tmp_path / "a")
    second_root, second_manifest = run_generator(tmp_path / "b")

    first_hashes = _tree_hashes(first_root / "tests")
    second_hashes = _tree_hashes(second_root / "tests")

    assert first_hashes, "生成结果为空"
    assert set(first_hashes) == set(second_hashes), "两次生成的文件集合不一致"
    differing = [name for name in first_hashes if first_hashes[name] != second_hashes[name]]
    assert differing == [], f"同 seed 输出不一致：{differing}"
    assert first_manifest["seed"] == second_manifest["seed"]


def test_different_seed_produces_different_corpus(tmp_path, run_generator) -> None:
    """换 seed → 语料内容不同（证明生成器真的在用种子，不是写死数据）。"""

    first_root, _ = run_generator(tmp_path / "seed-a", seed=20260101)
    second_root, _ = run_generator(tmp_path / "seed-b", seed=20260202)

    first_hashes = _tree_hashes(first_root / "tests" / "samples")
    second_hashes = _tree_hashes(second_root / "tests" / "samples")
    assert first_hashes["语料_病例事实.jsonl"] != second_hashes["语料_病例事实.jsonl"]


def test_committed_corpus_matches_generator(tmp_path, run_generator) -> None:
    """仓库内已落盘的语料 == 生成器当前产物（夹具不会悄悄漂移）。"""

    out_root, _manifest = run_generator(tmp_path / "fresh")
    for relative in (
        "tests/samples/语料_主集_真实形态.xlsx",
        "tests/samples/语料_主集_合并表头.xlsx",
        "tests/samples/语料_主集.csv",
        "tests/samples/语料_主集_GB18030.csv",
        "tests/samples/语料_主集_缺列.xlsx",
        "tests/samples/语料_主集_旧格式.xls",
        "tests/samples/语料_病例事实.jsonl",
        "tests/samples/语料_噪声清单.json",
        "tests/stress/压力集_200例_不参与通过判定.jsonl",
        "tests/stress/压力集_200例_不参与通过判定.xlsx",
    ):
        committed = PROJECT_ROOT / relative
        fresh = out_root / relative
        assert committed.exists(), f"仓库内缺少语料文件：{relative}"
        assert fresh.exists(), f"生成器未产出：{relative}"
        assert _sha256(committed) == _sha256(fresh), f"仓库内语料与生成器产物不一致：{relative}"


def test_generator_runs_in_offline_mode_without_network(tmp_path) -> None:
    """``--offline`` 下正常产出且断网守卫已启用。"""

    proc = subprocess.run(
        [sys.executable, str(GEN_SCRIPT), "--out-root", str(tmp_path / "offline"), "--offline"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"断网模式失败：{proc.stdout}\n{proc.stderr}"
    assert "断网守卫已启用" in proc.stdout, f"未声明断网守卫：{proc.stdout}"
    assert (tmp_path / "offline" / "tests" / "samples" / "语料_噪声清单.json").exists()


def test_offline_guard_blocks_socket_connections() -> None:
    """断网守卫真的把 socket 连接堵死（不是摆设）。"""

    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
    try:
        import gen_corpus
    finally:
        sys.path.pop(0)

    import socket

    # 守卫是**全局**猴补丁：不还原会毒害后续所有需要本地 socket 的用例
    # （集成平台协议替身就起在本机 socket 上）。
    original_connect = socket.socket.connect
    original_create_connection = socket.create_connection
    original_getaddrinfo = socket.getaddrinfo
    gen_corpus.install_offline_guard()
    try:
        with pytest.raises(gen_corpus.OfflineViolation):
            socket.create_connection(("example.invalid", 80), timeout=1)
    finally:
        socket.socket.connect = original_connect
        socket.create_connection = original_create_connection
        socket.getaddrinfo = original_getaddrinfo


def test_scale_acceptance(generated_corpus) -> None:
    """规模门槛：主集 ≥400 例、脏记录 ≥60 条、压力集 ≥200 例 × 5 要素 ≥1000 次。"""

    _out_root, manifest = generated_corpus
    counts = manifest["counts"]
    assert counts["main_case_facts"] >= 400, counts
    assert counts["dirty_records"] >= 60, counts
    assert counts["stress_case_facts"] >= 200, counts
    assert counts["stress_field_decisions"] >= 1000, counts
    assert counts["stress_field_decisions"] == counts["stress_case_facts"] * 5


def test_every_noise_type_is_exercised(generated_corpus) -> None:
    """每种噪声类型都在语料里真实出现（噪声清单不是空话）。"""

    _out_root, manifest = generated_corpus
    seen: set[str] = set()
    for noise_types in manifest["case_noise"].values():
        seen.update(noise_types)
    expected = {
        "MISSING_CELL",
        "EMPTY_ROW",
        "DUPLICATE_ROW",
        "EXCEL_SERIAL",
        "RARE_CHAR",
        "MISSING_SUSPECTIBILITY",
        "ENUM_OUT_OF_DOMAIN",
        "SAME_INPATIENT_DIFF_TIMES",
        "MULTI_SPECIMEN",
        "NO_STATUS_BIT",
        "TEMPERATURE_GAP",
        "TIME_ORDER",
        "MULTI_DRUG_ROWS",
    }
    assert expected <= seen, f"未出现的噪声类型：{sorted(expected - seen)}"


def test_case_key_matches_product_formula(generated_corpus) -> None:
    """语料里的 case_key 与产品侧派生公式一致（两处实现交叉对拍）。"""

    from infection_scan.normalize import derive_case_key

    out_root, _manifest = generated_corpus
    facts_path = out_root / "tests" / "samples" / "语料_病例事实.jsonl"
    lines = facts_path.read_text(encoding="utf-8").splitlines()
    for line in lines[::37]:
        record = json.loads(line)
        expected = derive_case_key(
            record["input"]["inpatient_no"],
            record["input"]["inpatient_times"],
            CORPUS_CASE_KEY_SECRET,
        )
        assert record["case_key"] == expected


def test_same_inpatient_no_different_times_stay_separate(generated_corpus) -> None:
    """同住院号不同住院次数 → 两个不同的 case_key（不得合并成一例）。"""

    out_root, _manifest = generated_corpus
    facts_path = out_root / "tests" / "samples" / "语料_病例事实.jsonl"
    by_inpatient: dict[str, set[str]] = {}
    for line in facts_path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        key = record["input"]["inpatient_no"]
        by_inpatient.setdefault(key, set()).add(record["case_key"])
    shared = {k: v for k, v in by_inpatient.items() if len(v) > 1}
    assert shared, "语料里没有同住院号不同住院次数的样本"
    for key, case_keys in shared.items():
        assert len(case_keys) == 2, f"{key} 的 case_key 应互不相同：{case_keys}"
        times = {
            json.loads(line)["input"]["inpatient_times"]
            for line in facts_path.read_text(encoding="utf-8").splitlines()
            if json.loads(line)["input"]["inpatient_no"] == key
        }
        assert len(times) > 1, "同住院号样本的住院次数应不同"


def test_gb18030_file_is_not_utf8_decodable(generated_corpus) -> None:
    """GB18030 语料：UTF-8 解码失败、GB18030 解码成功 → 逼出适配器的编码分支。"""

    out_root, _manifest = generated_corpus
    path = out_root / "tests" / "samples" / "语料_主集_GB18030.csv"
    raw = path.read_bytes()
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    text = raw.decode("gb18030")
    assert "备注" in text


def test_old_xls_is_html_table(generated_corpus) -> None:
    """旧版 .xls 实为 HTML 表格编码（须按内容嗅探判型，而非只看扩展名）。"""

    out_root, _manifest = generated_corpus
    path = out_root / "tests" / "samples" / "语料_主集_旧格式.xls"
    raw = path.read_bytes()
    assert raw.lstrip().startswith(b"<html")
    assert "<table" in raw.decode("gbk")


def test_dropped_column_workbook_lacks_expected_column(generated_corpus) -> None:
    """缺列工作簿确实少了「敏感结果」列 → 摄入期应整批拒收。"""

    out_root, _manifest = generated_corpus
    path = out_root / "tests" / "samples" / "语料_主集_缺列.xlsx"
    workbook = load_workbook(path, data_only=True)
    try:
        sheet = workbook.active
        header = [str(cell.value) for cell in sheet[2] if cell.value]
    finally:
        workbook.close()
    assert "敏感结果" not in header
    assert "标本号" in header


def test_merged_header_workbook_has_merged_cells(generated_corpus) -> None:
    """合并表头形态确实含合并单元格（表头摊平逻辑要能处理）。"""

    out_root, _manifest = generated_corpus
    path = out_root / "tests" / "samples" / "语料_主集_合并表头.xlsx"
    workbook = load_workbook(path)
    try:
        sheet = workbook.active
        assert len(list(sheet.merged_cells.ranges)) >= 5
    finally:
        workbook.close()
