"""三路摄入失败的**统一登记结构**与「待人工处理清单」落地。

三路取数形态的失败长得都不一样：只读视图路失败在**视图**上（哪张视图、哪个
列名对不上），文件投递路失败在**行���列**上（第 N 行第 M 列），接口路失败在
**页码 / 消息控制号**上。但对院感科和信息科来说，问题只有三个：

1. **出什么事了**（稳定错误码，不随实现变）
2. **在哪**（载体 + 坐标：视图名 / 文件名+行列 / 接口路径+页码）
3. **谁来处理、能不能重投**（处理建议 + 可重投标记 + 是否整批拒收）

本模块把这三件事收敛成一份登记结构 :class:`IngestFailure`，三条 adapter 的
问题清单都汇进 :class:`FailureRegistry`，再落成结构化清单
``out/pending_ingest.csv``——检验科与信息科分头处理，不必读日志。

**失败不静默改数据**：登记失败**不等于**丢弃数据。整批拒收（列不齐、编码
全败、token 过期）会在清单里标 ``整批拒收=是``，本批不进入判定链；部分失败
（3 行脏数据 + 20 行正常）只把脏行进清单，正常数据照常入库并进入判定链。
"""

from __future__ import annotations

import csv
import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..normalize import IngestIssue

#: 清单时间戳格式（与 README「输出样例」一致）
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


class CarrierKind:
    """失败载体类型。"""

    #: 只读 SQL 视图
    VIEW = "只读视图"
    #: 文件投递（投递目录里的某份文件）
    FILE = "文件投递"
    #: 集成平台接口 / HL7 前置机
    API = "集成接口"


#: 统一清单的列（顺序固定）
PENDING_COLUMNS: tuple[str, ...] = (
    "来源类型",
    "来源",
    "行号",
    "列名",
    "原因码",
    "说明",
    "整批拒收",
    "可重投",
    "发生时刻",
    "处理建议",
)


@dataclass(frozen=True)
class IngestFailure:
    """一条摄入失败的统一登记。"""

    #: 稳定错误码（三路各自的命名空间：LIS_DB_ / FILE_ / LIS_API_ / HL7_ / NORMALIZE_）
    error_code: str
    #: 载体类型（见 :class:`CarrierKind`）
    carrier_kind: str
    #: 载体定位：视图名 / 文件名 / 接口路径
    carrier: str
    #: 原因摘要（不含连接串、token 等凭据）
    detail: str
    #: 行号（文件路）
    row: int | None = None
    #: 列名（文件路）
    column: str | None = None
    #: 本批是否整批拒收（True = 这一批不进入判定链，等重投）
    rejected_batch: bool = False
    #: 是否可重投（不重投就得改数据或改配置）
    retryable: bool = False
    #: 发生时刻（``YYYY-MM-DD HH:MM:SS``）
    occurred_at: str = ""
    #: 给院方的可执行建议
    hint: str = ""

    def as_row(self) -> dict[str, str]:
        """落成清单的一行。"""

        return {
            "来源类型": self.carrier_kind,
            "来源": self.carrier,
            "行号": "" if self.row is None else str(self.row),
            "列名": self.column or "",
            "原因码": self.error_code,
            "说明": self.detail,
            "整批拒收": "是" if self.rejected_batch else "否",
            "可重投": "是" if self.retryable else "否",
            "发生时刻": self.occurred_at,
            "处理建议": self.hint,
        }

    @property
    def location(self) -> str:
        """一行说清「在哪」：文件给到行列，视图给到视图名，接口给到路径。"""

        if self.row is not None:
            return f"{self.carrier} 第 {self.row} 行" + (f" {self.column} 列" if self.column else "")
        return self.carrier


def now_stamp(moment: dt.datetime | None = None) -> str:
    """清单用的发生时刻。"""

    return (moment or dt.datetime.now()).strftime(TIMESTAMP_FORMAT)


def hint_for(error_code: str) -> str:
    """按错误码取院方可执行建议（三路 adapter 各自的 HINTS 合并而来）。"""

    from .api_adapter import HINTS as API_HINTS  # 局部导入：避免模块级循环
    from .db_adapter import HINTS as DB_HINTS
    from .file_adapter import HINTS as FILE_HINTS
    from .hl7 import HINTS as HL7_HINTS

    for table in (FILE_HINTS, DB_HINTS, API_HINTS, HL7_HINTS):
        text = table.get(error_code)
        if text:
            return text
    return ""


@dataclass
class FailureRegistry:
    """一批摄入失败的登记表。"""

    failures: list[IngestFailure] = field(default_factory=list)
    #: 本批是否整批拒收（任一载体整批拒收即算）
    batch_rejected: bool = False

    # -- 写入 ---------------------------------------------------------------

    def add(
        self,
        issue: IngestIssue | IngestFailure,
        *,
        carrier_kind: str,
        carrier: str = "",
        rejected_batch: bool = False,
        hint: str = "",
        occurred_at: str = "",
    ) -> IngestFailure:
        """登记一条失败（接受 ``IngestIssue`` 或已登记好的 ``IngestFailure``）。"""

        if isinstance(issue, IngestFailure):
            failure = issue
        else:
            failure = IngestFailure(
                error_code=issue.error_code,
                carrier_kind=carrier_kind,
                carrier=carrier or issue.source,
                detail=issue.detail,
                row=issue.row,
                column=issue.column,
                rejected_batch=rejected_batch,
                retryable=bool(issue.retryable),
                occurred_at=occurred_at or now_stamp(),
                hint=hint or hint_for(issue.error_code),
            )
        self.failures.append(failure)
        if failure.rejected_batch:
            self.batch_rejected = True
        return failure

    def extend(
        self,
        issues: Iterable[IngestIssue],
        *,
        carrier_kind: str,
        carrier: str = "",
        rejected_batch: bool = False,
    ) -> None:
        """把一批问题登记进来。"""

        for issue in issues:
            self.add(
                issue,
                carrier_kind=carrier_kind,
                carrier=carrier,
                rejected_batch=rejected_batch,
            )

    # -- 从三路结果汇总 -----------------------------------------------------

    def collect_db(self, result: Any) -> "FailureRegistry":
        """汇总只读视图路：每条问题按其载体视图定位。"""

        rejected = bool(getattr(result, "batch_suspended", False))
        for issue in getattr(result, "issues", []):
            self.add(
                issue,
                carrier_kind=CarrierKind.VIEW,
                carrier=issue.source,
                rejected_batch=rejected,
            )
        for state in getattr(result, "view_states", {}).values():
            if getattr(state, "status", "") == "unavailable" and state.error_code:
                self.add(
                    IngestFailure(
                        error_code=state.error_code,
                        carrier_kind=CarrierKind.VIEW,
                        carrier=state.view,
                        detail=state.detail or "该视图不可用，其对应要素不可判",
                        rejected_batch=rejected,
                        retryable=False,
                        occurred_at=now_stamp(),
                        hint=hint_for(state.error_code),
                    ),
                    carrier_kind=CarrierKind.VIEW,
                )
        return self

    def collect_file(self, result: Any) -> "FailureRegistry":
        """汇总文件投递路：载体为文件名，行列坐标来自问题条目。"""

        rejected = bool(getattr(result, "rejected_batch", False))
        for issue in getattr(result, "issues", []):
            self.add(
                issue,
                carrier_kind=CarrierKind.FILE,
                carrier=issue.source,
                rejected_batch=rejected,
            )
        return self

    def collect_api(self, result: Any) -> "FailureRegistry":
        """汇总接口路：载体为接口路径 / 报文来源。"""

        rejected = bool(getattr(result, "rejected_batch", False))
        for issue in getattr(result, "issues", []):
            self.add(
                issue,
                carrier_kind=CarrierKind.API,
                carrier=issue.source or getattr(result, "source", ""),
                rejected_batch=rejected,
            )
        return self

    def collect_any(self, result: Any) -> "FailureRegistry":
        """按结果类型自动选汇总口径。"""

        if hasattr(result, "view_states"):
            return self.collect_db(result)
        if hasattr(result, "file_states"):
            return self.collect_file(result)
        if hasattr(result, "pages_fetched") or hasattr(result, "missing_pages"):
            return self.collect_api(result)
        return self.extend(
            getattr(result, "issues", []),
            carrier_kind=CarrierKind.API,
            carrier=getattr(result, "source", ""),
        )

    # -- 读出 ---------------------------------------------------------------

    def rows(self) -> list[dict[str, str]]:
        """清单行（列序固定）。"""

        return [failure.as_row() for failure in self.failures]

    def summary(self) -> dict[str, int]:
        """按错误码汇总条数。"""

        counts: dict[str, int] = {}
        for failure in self.failures:
            counts[failure.error_code] = counts.get(failure.error_code, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))

    def write_csv(self, path: str | Path) -> Path:
        """落成待人工处理清单（utf-8-sig，检验科用 Excel 双击打开不乱码）。"""

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(PENDING_COLUMNS))
            writer.writeheader()
            for row in self.rows():
                writer.writerow(row)
        return target

    def __len__(self) -> int:
        return len(self.failures)

    def __iter__(self):
        return iter(self.failures)


def registry_from_results(results: Sequence[Any]) -> FailureRegistry:
    """把多路结果合成一份登记表（一次扫描可能同时跑视图路与投递路）。"""

    registry = FailureRegistry()
    for result in results:
        registry.collect_any(result)
    return registry


def summarize_carriers(registry: FailureRegistry) -> Mapping[str, int]:
    """按载体类型汇总条数（院感科分头派活时用）。"""

    counts: dict[str, int] = {}
    for failure in registry.failures:
        counts[failure.carrier_kind] = counts.get(failure.carrier_kind, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
