"""住院视图统计：同期住院患者总数（发病例次率的分母，附录 A.4.1）。

**为什么单独一个模块**：发病(例次)率的分母是「同期住院患者总数」，它只能从
**住院视图按监测月份统计** —— 从候选表反推是错的：候选表里只有感染病例，
拿它当分母等于把分母缩成感染面，算出来的率恒等于 100%。住院视图里没有病原学
回报，**不产出病例记录**，因此它在 :mod:`infection_scan.ingest.db_adapter` 里
是**单独读**的（不进五视图判定链取数）。

**计数基准是院内细则**：标准只写「同期住院患者总数」，**没规定**按入院日期
落月还是出院日期落月、也没规定按患者数还是住院人次。本轮默认按**入院日期**
落月、按**患者数**（住院号去重）统计 —— 这条写在口径条目
``RULE_R27_INPATIENT_CENSUS`` 里，标「经验推断 · 待院方确认」，院方改了只改
那个常量（改 ``basis`` 参数即可），不动统计代码。

**取不到就说取不到**：住院视图不可用（连不上 / 权限不足 / 字段改名 / 超时）时，
本模块把失败按稳定错误码原样抛出，**不拿候选表反推一个数字凑分母** —— 分母
错了，率就是错的，而且看不出来。
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ..checkers.rule_spec import (
    CENSUS_BASIS_ADMISSION,
    CENSUS_BASIS_DISCHARGE,
    CENSUS_BASIS_VALUES,
    DEFAULT_CENSUS_BASIS,
)
from .db_adapter import (
    DbAdapterError,
    DbTarget,
    HIS_INPATIENT_VIEW,
)

__all__ = [
    "CENSUS_ERROR_CODES",
    "CensusError",
    "ViewInpatientCensus",
    "build_census",
    "read_census",
]


#: 稳定错误码 → 一句话说明
CENSUS_ERROR_CODES: dict[str, str] = {
    "CENSUS_BASIS_UNKNOWN": "住院患者总数的计数基准取值不在允许值域内",
    "CENSUS_DATE_INVALID": "住院视图的日期无法解析，该行未计入分母",
    "CENSUS_VIEW_UNAVAILABLE": "住院视图未取到，同期住院患者总数无法统计",
}


class CensusError(RuntimeError):
    """住院患者统计错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str = "CENSUS_VIEW_UNAVAILABLE") -> None:
        super().__init__(message)
        self.code = code


_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def _period_of(value: Any) -> str:
    """从一个日期取值里取出监测月份（``YYYY-MM``）。

    取不出 → 抛 :class:`CensusError`（``CENSUS_DATE_INVALID``）：宁可报出来，
    也不把一条住院记录悄悄丢在分母外面。
    """

    if isinstance(value, dt.datetime):
        return f"{value.year:04d}-{value.month:02d}"
    if isinstance(value, dt.date):
        return f"{value.year:04d}-{value.month:02d}"
    text = str(value or "").strip()
    match = _DATE_RE.match(text)
    if not match:
        raise CensusError(
            f"住院视图的日期无法解析：{value!r}（应为 YYYY-MM-DD）",
            "CENSUS_DATE_INVALID",
        )
    return f"{match.group(1)}-{match.group(2)}"


@dataclass(frozen=True)
class ViewInpatientCensus:
    """由住院视图统计出的同期住院患者总数。

    * ``counts`` —— ``{监测月份: 患者数}``（住院号去重）；
    * ``basis`` —— 计数基准（入院日期 / 出院日期落月）；
    * ``source_view`` —— 数据来源视图名（界面与周报要写清「分母从哪来」）；
    * ``skipped_rows`` —— 因日期缺失/无法解析而**未计入**的行数（不静默吞掉）。
    """

    counts: Mapping[str, int] = field(default_factory=dict)
    basis: str = DEFAULT_CENSUS_BASIS
    source_view: str = HIS_INPATIENT_VIEW.name
    skipped_rows: int = 0

    def count_for(self, period: str) -> int:
        """该监测月份的同期住院患者总数；未统计到 → 抛错（不返回 0 冒充）。"""

        key = str(period or "").strip()
        if key not in self.counts:
            raise CensusError(
                f"监测月份 {key} 的同期住院患者总数未取到（住院视图未覆盖该月）",
                "CENSUS_VIEW_UNAVAILABLE",
            )
        return int(self.counts[key])

    def periods(self) -> Sequence[str]:
        """统计到的监测月份（升序）。"""

        return tuple(sorted(self.counts))


def build_census(
    rows: Sequence[Mapping[str, Any]],
    *,
    basis: str = DEFAULT_CENSUS_BASIS,
    source_view: str = HIS_INPATIENT_VIEW.name,
) -> ViewInpatientCensus:
    """由住院视图的行统计出各监测月份的住院患者数。

    * 分组键 = 计数基准日期所在的监测月份；
    * 每组内按**住院号去重**（同一患者多次住院按不同住院次数计，但同一住院次
      只算一个人）；
    * 日期缺失或无法解析的行 → 计入 ``skipped_rows``，**不静默丢弃**。
    """

    basis_text = str(basis or "").strip()
    if basis_text not in CENSUS_BASIS_VALUES:
        raise CensusError(
            f"住院患者总数的计数基准非法：{basis!r} 不在 {CENSUS_BASIS_VALUES} 内",
            "CENSUS_BASIS_UNKNOWN",
        )
    date_column = (
        "入院日期" if basis_text == CENSUS_BASIS_ADMISSION else "出院日期"
    )

    patients: dict[str, set[str]] = {}
    skipped = 0
    for row in rows:
        patient_no = str(row.get("住院号", "") or "").strip()
        if not patient_no:
            skipped += 1
            continue
        raw_date = row.get(date_column, "")
        try:
            period = _period_of(raw_date)
        except CensusError:
            skipped += 1
            continue
        patients.setdefault(period, set()).add(patient_no)

    counts = {period: len(members) for period, members in patients.items()}
    return ViewInpatientCensus(
        counts=counts,
        basis=basis_text,
        source_view=source_view,
        skipped_rows=skipped,
    )


def read_census(
    config: Any = None,
    *,
    connector_factory: Callable[[DbTarget], Any] | None = None,
    timeout_s: float | None = None,
    basis: str = DEFAULT_CENSUS_BASIS,
) -> ViewInpatientCensus:
    """读住院视图并统计同期住院患者总数。

    住院视图不可用 → 抛 :class:`CensusError`（``CENSUS_VIEW_UNAVAILABLE``），
    消息里带底层稳定错误码（连不上 / 权限不足 / 字段改名 / 超时 / 编码）。
    **不用候选表反推分母** —— 分母取不到就说取不到。
    """

    # 延迟导入：db_adapter 依赖 config，config 不依赖本模块，这里避免循环导入
    from .db_adapter import DbAdapter

    adapter = DbAdapter(
        config,
        connector_factory=connector_factory,
        timeout_s=timeout_s,
    )
    rows, error = adapter.read_inpatient_view()
    if error is not None:
        raise CensusError(
            f"住院视图未取到（{error.code}）：{error.message}",
            "CENSUS_VIEW_UNAVAILABLE",
        )
    return build_census(rows, basis=basis)
