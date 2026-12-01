"""判定链并发 / 幂等 / 续跑测试的共用夹具。

放在 ``tests/fixtures/`` 下（与 ``stub_db.py`` / ``stub_api.py`` 同级），
**不参与金标准指标**——它只是把「一条病例记录」「一张可计数的注册表」
「一个本地状态库」摆出来，让 id 33 的两个测试文件共用同一套口径。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from infection_scan.checkers.antibiotic import AntibioticChecker
from infection_scan.checkers.culture import CultureChecker
from infection_scan.checkers.diagnosis import DiagnosisChecker
from infection_scan.checkers.operation import OperationChecker
from infection_scan.checkers.registry import ELEMENTS, CheckerRegistry, ElementChecker, InputField
from infection_scan.checkers.temperature import TemperatureChecker
from infection_scan.checkers.verdict import Verdict
from infection_scan.chain.persist import ChainStore
from infection_scan.normalize import CaseRecord

__all__ = [
    "ProcessAbort",
    "AbortingChecker",
    "make_record",
    "make_registry",
    "make_store",
]


class ProcessAbort(BaseException):
    """模拟**进程退出**（信号中断）。

    刻意继承 ``BaseException`` 而不是 ``Exception``：判定链的单步降级只捕获
    ``Exception``（那是「这一步判错」），而进程退出**不该**被当成单步失败降级
    ——链必须真的停下来，续跑才有意义。
    """


class AbortingChecker(ElementChecker):
    """必崩检查器：抛 :class:`ProcessAbort`，模拟进程在第 N 步被中断。"""

    element = "手术"
    name = "aborting-operation"
    description = "必崩检查器（测试用）：模拟进程退出，验证断点续跑"
    basis_ref = "WS/T 312—2023 附录 A.2.1"
    source_views = ("HIS_手术视图",)
    inputs = {
        "operation": InputField(
            name="operation", type="array", description="手术记录列表（测试用）"
        ),
    }

    def check(self, record, source_views=None) -> Verdict:  # noqa: ANN001
        raise ProcessAbort("模拟进程退出（信号中断）")


def make_record(**overrides: Any) -> CaseRecord:
    """一条最小病例记录（五要素上下文都取到）。"""

    base: dict[str, Any] = {
        "case_key": "04e0a31d4d408a55#1",
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [{"drug": "头孢曲松", "result": "敏感"}],
        "culture_send_date": dt.date(2026, 2, 1),
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
        "diagnosis": [{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
        "operation": [
            {
                "name": "剖腹探查术",
                "code": "54.25",
                "time": "2026-01-20",
                "incision_type": "清洁切口",
            }
        ],
        "antibiotic_order": [
            {
                "name": "环丙沙星",
                "start": "2026-01-30",
                "stop": "2026-02-04",
                "status": "已停",
            }
        ],
        "temperature": [{"time": "2026-02-01T06:00:00", "value": 36.8}],
    }
    base.update(overrides)
    return CaseRecord(**base)


def make_registry(
    counter: dict[str, int] | None = None,
    *,
    replace: dict[str, ElementChecker] | None = None,
) -> CheckerRegistry:
    """一张只含五要素的注册表。

    ``counter`` 给定时，**每个要素的检查器被调用一次就记一次数**——用来断言
    「这一轮到底重算了没有」。计数打在实例的 ``check`` 上（不改全局注册表）。
    """

    registry = CheckerRegistry()
    checkers: dict[str, ElementChecker] = {
        "诊断": DiagnosisChecker(),
        "培养": CultureChecker(),
        "手术": OperationChecker(),
        "抗菌药物": AntibioticChecker(),
        "体温": TemperatureChecker(),
    }
    checkers.update(replace or {})
    for element in ELEMENTS:
        checker = checkers[element]
        if counter is not None:
            original = checker.check

            def _wrapped(
                record,
                source_views=None,
                _original=original,
                _element=element,
            ) -> Verdict:
                counter[_element] = counter.get(_element, 0) + 1
                return _original(record, source_views=source_views)

            checker.check = _wrapped  # type: ignore[method-assign]
        registry.register(checker)
    return registry


def make_store(tmp_path: Path, name: str = "chain.sqlite3") -> ChainStore:
    """一个落在临时目录里的本地状态库。"""

    return ChainStore(tmp_path / name)
