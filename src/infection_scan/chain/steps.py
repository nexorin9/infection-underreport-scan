"""步骤账（**只增不改**）：判定链每一步的结论、依据、来源、耗时。

**这一层的来历**：源产品把「多步执行」做成**可回看的步骤对象**——
``github_ref/smolagents/src/smolagents/memory.py:51-90`` ``ActionStep`` 是每一步
的一等留痕对象（``step_number`` / ``timing`` / ``error`` / ``action_output``），
``:214-277`` ``AgentMemory`` 把它串成序列并提供两条取数口径：
``get_full_steps()``（``:242``，按需取全步骤）与 ``replay()``（``:248``，回放历史
步骤）。源产品的步骤之所以能追责，靠的是**步骤对象不被事后改写**——memory 里
装的是对象，不是可覆盖的字典。

本轮把「步骤一等留痕」改写成**医院口径的步骤账**：

======================  ==============================  ==============================
关注点                  源产品                          本轮步骤账
======================  ==============================  ==============================
步骤内容                模型输入 / 工具调用 / 观察 /    **要素级结论**：结论值 + 依据
                        模型输出 / token 用量           条款号 + 来源清单 + 耗时
内存载体                ``AgentMemory.steps`` 列表     :class:`StepLedger`（**只增
                        （``reset()`` 可整段清空）      不改**）
写入语义                覆盖式赋值（``steps[-1] = x``）  **追加**：同一 ``(case_key,
                        换掉旧步骤                       element, rule_version)`` 重跑
                                                      → 追加新行（``revision`` 递增），
                                                      **旧行内容一字不改**
回看口径                ``get_full_steps()`` 全量回看    按 ``case_key`` 取全步骤序列
                                                      （有序）；按 ``case_key +
                                                      rule_version`` 取历史版本序列
                                                      （回放 / 升版影响分析用）
模型字段                ``model_output`` / ``token_usage`` **删除**（本轮
                                                      ``ai_role: none``，没有模型
                                                      可调）
凭据泄漏                步骤里可能带模型原文            ``error`` 只留**异常摘要**，
                                                      连接串 / 口令 / token 一律
                                                      脱敏后才落账
======================  ==============================  ==============================

**为什么「只增不改」是硬纪律**：院感科要回答的是「**当时**是怎么判的」。
口径升版后同一条病例会重跑一次——如果重跑覆盖旧行，事后追责就只剩「最后一次」
的口径，没法回答「上周那个结论是按哪版口径、按哪张表判出来的」。所以旧行
必须原样留着，新行追加在后面，``revision`` 递增，两行都在。

**步骤账只落脱敏 ``case_key``**：``case_key`` 形如 ``<16 位十六进制>#<住院次数>``
（HMAC 派生，见 ``normalize.derive_case_key``），**不含**姓名 / 床号 / 身份证 /
原始住院号，且不可反解。写入时按此形态校验——形态不对直接拒收，不静默落账。

**落盘**：JSONL，一行一步，**追加写**（``open(..., "a")``），从不重写既有行。

字段清单、查询口径与对照表见 ``docs/CHAIN.md`` §10。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from ..checkers.registry import ELEMENTS
from ..checkers.rule_spec import ELEMENT_CANDIDATE
from ..checkers.verdict import VERDICT_VALUES

__all__ = [
    "STEP_ERROR_CODES",
    "STEP_LEDGER_COLUMNS",
    "StepEntry",
    "StepLedger",
    "StepLedgerError",
    "assert_desensitized_case_key",
    "record_chain_result",
    "scrub_secrets",
]


# ---------------------------------------------------------------------------
# 稳定错误码（界面与 doctor 自检按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

STEP_ERROR_CODES: dict[str, str] = {
    "STEP_CASE_KEY_INVALID": "病例主键不是脱敏形态（HMAC 派生 + 住院次数），拒绝落账",
    "STEP_ELEMENT_INVALID": "要素名不在五要素取值域内",
    "STEP_VERDICT_INVALID": "结论值不在四值取值域内",
    "STEP_BASIS_REF_MISSING": "缺少依据条款号，不落半条结论",
    "STEP_SOURCE_VIEWS_MISSING": "缺少来源清单，不落半条结论",
    "STEP_RULE_VERSION_MISSING": "缺少口径版本，无法定位是哪一版口径判的",
    "STEP_DURATION_INVALID": "耗时非法（不得为负）",
    "STEP_LEDGER_READ_FAILED": "步骤账文件读不出（格式非法或编码异常）",
}


class StepLedgerError(RuntimeError):
    """步骤账写入 / 读取错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 脱敏：连接串 / 口令 / token
# ---------------------------------------------------------------------------

#: 异常摘要的最大长度（超出截断）。与判定链 runner 的口径一致：
#: 步骤账里留的是「异常摘要」，不是异常全文——够定位，不无限长。
ERROR_SUMMARY_MAX_CHARS = 200

#: 形如 ``scheme://user:pass@host/db`` 的连接串。
_DSN_PATTERN = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s'\";,]+")

#: 形如 ``jdbc:<驱动>:<连接串>`` 的 JDBC / ODBC 连接串。
_JDBC_PATTERN = re.compile(r"\b(?:jdbc|odbc):[^\s'\";,]+")

#: ``password`` / ``passwd`` / ``token`` 这类「键 = 值」形态的凭据。
_SECRET_PAIR_PATTERN = re.compile(
    r"(?i)\b(password|passwd|pwd|pass|secret|token|api[_-]?key|access[_-]?key)\s*[=:]\s*"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)

#: ``Bearer xxxxx`` 形态的令牌。
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+")

#: 脱敏后替换成的占位（不含任何原值片段）。
REDACTED = "[已脱敏]"


def scrub_secrets(text: str | None) -> str:
    """把异常摘要里的连接串 / 口令 / token 脱敏。

    **只脱敏，不改业务语义**：脱敏后仍保留「哪个视图、哪个字段、哪一列」这些
    信息科排障要用的定位信息。脱敏后的值统一替换成 :data:`REDACTED`，
    不保留任何原值片段（连长度都不保留，避免从长度反推口令）。
    """

    raw = "" if text is None else str(text)
    if not raw:
        return ""
    cleaned = _JDBC_PATTERN.sub(REDACTED, raw)
    cleaned = _DSN_PATTERN.sub(REDACTED, cleaned)
    cleaned = _SECRET_PAIR_PATTERN.sub(lambda m: f"{m.group(1)}={REDACTED}", cleaned)
    cleaned = _BEARER_PATTERN.sub(f"Bearer {REDACTED}", cleaned)
    return cleaned


def _truncate(text: str, limit: int = ERROR_SUMMARY_MAX_CHARS) -> str:
    """截断到指定长度（超长时补一句「已截断」）。"""

    if len(text) <= limit:
        return text
    return text[:limit] + f"…（已截断，原长 {len(text)} 字符）"


#: 脱敏 ``case_key`` 的形态：16 位小写十六进制 + ``#`` + 住院次数。
_CASE_KEY_PATTERN = re.compile(r"^[0-9a-f]{16}#\d+$")


def assert_desensitized_case_key(case_key: str) -> None:
    """校验 ``case_key`` 是脱敏形态（HMAC 派生 + 住院次数）。

    形态不对 → 抛 :class:`StepLedgerError`（``STEP_CASE_KEY_INVALID``）：
    步骤账是审计件，形态不对的键**不落账**，也不静默改写成「看着像」的键。
    """

    text = str(case_key or "").strip()
    if not _CASE_KEY_PATTERN.match(text):
        raise StepLedgerError(
            f"病例主键不是脱敏形态：{text!r}；步骤账只接受 <16 位十六进制>#<住院次数> "
            f"（HMAC 派生，不含姓名 / 床号 / 身份证 / 原始住院号）",
            "STEP_CASE_KEY_INVALID",
        )


# ---------------------------------------------------------------------------
# 步骤条目
# ---------------------------------------------------------------------------

#: 步骤账的列（顺序固定，CSV / JSONL 通用）
STEP_LEDGER_COLUMNS: tuple[str, ...] = (
    "seq",
    "revision",
    "case_key",
    "element",
    "verdict",
    "basis_ref",
    "source_views",
    "duration_ms",
    "error",
    "rule_version",
    "created_at",
    "step_number",
    "status",
    "rule_id",
)

#: 步骤账允许的要素名（五要素 + 候选级归并步）
ALLOWED_ELEMENTS: tuple[str, ...] = tuple(ELEMENTS) + (ELEMENT_CANDIDATE,)


def now_stamp(moment: dt.datetime | None = None) -> str:
    """步骤账用的写入时刻（``YYYY-MM-DD HH:MM:SS``）。"""

    return (moment or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class StepEntry:
    """步骤账里的一行（**不可变**：写进去就不改）。

    九个必备字段（与判定链每步一一对应）：

    * ``case_key`` —— 脱敏病例主键（HMAC 派生 + 住院次数）；
    * ``element`` —— 判的是哪个要素（五要素之一，或候选级归并步）；
    * ``verdict`` —— 结论值（四值之一）；
    * ``basis_ref`` —— 依据条款号（含口径版本）；
    * ``source_views`` —— 读了哪几张表；
    * ``duration_ms`` —— 该步耗时（毫秒）。落的是**判定链实测的该步墙钟耗时**
      （``ChainStep.duration_ms``），不是检查器自报的内部计时——审计要看的是
      「这一步实际占了多久」，不是「检查器说自己算了多久」；
    * ``error`` —— 异常摘要（**已脱敏**、已截断）；正常步为空串；
    * ``rule_version`` —— 口径版本；
    * ``created_at`` —— 写入时刻。

    以下由步骤账在写入时补齐（调用方不传）：

    * ``seq`` —— 账内序号（追加顺序，查询排序的稳定依据）；
    * ``revision`` —— 同一 ``(case_key, element, rule_version)`` 的第几次写入；
    * ``step_number`` —— 该步在判定链里的次序；
    * ``status`` —— ``completed`` / ``degraded``；
    * ``rule_id`` —— 产出这条结论的口径条目 id（供升版影响分析取依赖集）。
    """

    case_key: str
    element: str
    verdict: str
    basis_ref: str
    source_views: tuple[str, ...]
    duration_ms: float
    error: str
    rule_version: str
    created_at: str
    seq: int = 0
    revision: int = 1
    step_number: int = 0
    status: str = "completed"
    rule_id: str = ""

    @property
    def step_key(self) -> tuple[str, str, str]:
        """去重键：同一病例 + 同一要素 + 同一口径版本。"""

        return (self.case_key, self.element, self.rule_version)

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用，列序 = :data:`STEP_LEDGER_COLUMNS`）。"""

        return {
            "seq": str(self.seq),
            "revision": str(self.revision),
            "case_key": self.case_key,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "source_views": ";".join(self.source_views),
            "duration_ms": f"{self.duration_ms:.3f}",
            "error": self.error,
            "rule_version": self.rule_version,
            "created_at": self.created_at,
            "step_number": str(self.step_number),
            "status": self.status,
            "rule_id": self.rule_id,
        }

    def has_error(self) -> bool:
        """该步是否带异常摘要（正常步为空串）。"""

        return bool(self.error)

    def to_json(self) -> dict[str, Any]:
        """落 JSONL 用（``source_views`` 保持数组形态，不拼串）。"""

        return {
            "seq": self.seq,
            "revision": self.revision,
            "case_key": self.case_key,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "source_views": list(self.source_views),
            "duration_ms": self.duration_ms,
            "error": self.error,
            "rule_version": self.rule_version,
            "created_at": self.created_at,
            "step_number": self.step_number,
            "status": self.status,
            "rule_id": self.rule_id,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "StepEntry":
        """从 JSONL 一行还原（读回时用）。"""

        try:
            return cls(
                case_key=str(payload["case_key"]),
                element=str(payload["element"]),
                verdict=str(payload["verdict"]),
                basis_ref=str(payload["basis_ref"]),
                source_views=tuple(str(item) for item in payload.get("source_views", ())),
                duration_ms=float(payload.get("duration_ms", 0.0)),
                error=str(payload.get("error", "")),
                rule_version=str(payload["rule_version"]),
                created_at=str(payload.get("created_at", "")),
                seq=int(payload.get("seq", 0)),
                revision=int(payload.get("revision", 1)),
                step_number=int(payload.get("step_number", 0)),
                status=str(payload.get("status", "completed")),
                rule_id=str(payload.get("rule_id", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StepLedgerError(
                f"步骤账行格式非法，无法还原：{exc}", "STEP_LEDGER_READ_FAILED"
            ) from exc


# ---------------------------------------------------------------------------
# 步骤账
# ---------------------------------------------------------------------------


@dataclass
class StepLedger:
    """步骤账：**只增不改**的留痕台账。

    * 写入 :meth:`append` —— **永远追加**，既有行一个字节都不改（同键重跑 →
      追加新行、``revision`` 递增）；
    * 取数 :meth:`steps_for` / :meth:`history_for` / :meth:`latest_for`；
    * 落盘 :meth:`append_jsonl`（追加写）/ :meth:`load_jsonl`（读回）。

    ``entries`` 里的 :class:`StepEntry` 是 **frozen dataclass**，改不动——
    「只增不改」不靠约定，靠类型。
    """

    entries: list[StepEntry] = field(default_factory=list)
    #: 账内序号计数器（单调递增，查询排序的稳定依据）
    _seq: int = 0

    # -- 写入 ---------------------------------------------------------------

    def append(
        self,
        *,
        case_key: str,
        element: str,
        verdict: str,
        basis_ref: str,
        source_views: Sequence[str],
        duration_ms: float,
        error: str = "",
        rule_version: str,
        created_at: str = "",
        step_number: int = 0,
        status: str = "completed",
        rule_id: str = "",
    ) -> StepEntry:
        """追加一步（**不覆盖任何既有行**）。

        写入前的校验逐条对应「不落半条结论」：

        1. ``case_key`` 必须是脱敏形态；
        2. ``element`` 必须在五要素（+ 候选级归并步）取值域内；
        3. ``verdict`` 必须在四值取值域内；
        4. ``basis_ref`` 非空 —— 没依据条款号的结论没法复核，不落账；
        5. ``source_views`` 非空 —— 说不清读了哪几张表的结论没法复核，不落账；
        6. ``rule_version`` 非空 —— 否则事后说不清是哪一版口径判的；
        7. ``duration_ms`` 不得为负。
        """

        assert_desensitized_case_key(case_key)

        if str(element) not in ALLOWED_ELEMENTS:
            raise StepLedgerError(
                f"要素名非法：{element!r}；可用：{list(ALLOWED_ELEMENTS)}",
                "STEP_ELEMENT_INVALID",
            )
        if str(verdict) not in VERDICT_VALUES:
            raise StepLedgerError(
                f"结论值非法：{verdict!r} 不在 {list(VERDICT_VALUES)} 内",
                "STEP_VERDICT_INVALID",
            )
        if not str(basis_ref).strip():
            raise StepLedgerError(
                f"要素「{element}」缺少依据条款号，不落半条结论",
                "STEP_BASIS_REF_MISSING",
            )
        views = tuple(str(item) for item in source_views)
        if not views:
            raise StepLedgerError(
                f"要素「{element}」缺少来源清单，不落半条结论",
                "STEP_SOURCE_VIEWS_MISSING",
            )
        if not str(rule_version).strip():
            raise StepLedgerError(
                f"要素「{element}」缺少口径版本，无法定位是哪一版口径判的",
                "STEP_RULE_VERSION_MISSING",
            )
        try:
            elapsed = float(duration_ms)
        except (TypeError, ValueError) as exc:
            raise StepLedgerError(
                f"耗时非法：{duration_ms!r}", "STEP_DURATION_INVALID"
            ) from exc
        if elapsed < 0:
            raise StepLedgerError(
                f"耗时非法（不得为负）：{duration_ms!r}", "STEP_DURATION_INVALID"
            )

        self._seq += 1
        revision = sum(
            1 for entry in self.entries if entry.step_key == (case_key, element, rule_version)
        ) + 1

        entry = StepEntry(
            case_key=str(case_key).strip(),
            element=str(element),
            verdict=str(verdict),
            basis_ref=str(basis_ref).strip(),
            source_views=views,
            duration_ms=elapsed,
            error=_truncate(scrub_secrets(error)),
            rule_version=str(rule_version).strip(),
            created_at=created_at or now_stamp(),
            seq=self._seq,
            revision=revision,
            step_number=int(step_number),
            status=str(status),
            rule_id=str(rule_id),
        )
        self.entries.append(entry)
        return entry

    def append_entry(self, entry: StepEntry) -> StepEntry:
        """把一条已构造好的 :class:`StepEntry` 追加进来（读回 / 补录用）。

        同样走一遍校验：**只增不改**与「不落半条结论」在两条写入路径上口径一致。
        """

        return self.append(
            case_key=entry.case_key,
            element=entry.element,
            verdict=entry.verdict,
            basis_ref=entry.basis_ref,
            source_views=entry.source_views,
            duration_ms=entry.duration_ms,
            error=entry.error,
            rule_version=entry.rule_version,
            created_at=entry.created_at,
            step_number=entry.step_number,
            status=entry.status,
            rule_id=entry.rule_id,
        )

    def extend(self, entries: Iterable[StepEntry]) -> None:
        """批量追加。"""

        for entry in entries:
            self.append_entry(entry)

    # -- 查询 ---------------------------------------------------------------

    def steps_for(self, case_key: str) -> tuple[StepEntry, ...]:
        """按 ``case_key`` 取**全步骤序列**（按写入顺序，跨口径版本）。

        这是「回看当时怎么走的」的入口：院感科点开一条候选，能看到它在每一版
        口径下、每个要素上分别判成了什么。
        """

        key = str(case_key).strip()
        return tuple(entry for entry in self.entries if entry.case_key == key)

    def history_for(
        self, case_key: str, rule_version: str | None = None
    ) -> tuple[StepEntry, ...]:
        """按 ``case_key``（可选再按 ``rule_version``）取历史版本序列。

        * ``rule_version`` 给了 → 只取该口径版本下的步骤（**回放**用：
          「按 v2 重跑一次，这一步当时判成什么」）；
        * 不给 → 全部口径版本混在一起按写入顺序（**升版影响分析**用：
          新旧两版的结论并排看）。
        """

        entries = self.steps_for(case_key)
        if rule_version is None:
            return entries
        version = str(rule_version).strip()
        return tuple(entry for entry in entries if entry.rule_version == version)

    def latest_for(self, case_key: str, element: str) -> StepEntry | None:
        """取某要素**最新一次**写入的结论（没有则 ``None``）。

        升版影响分析要拿「旧结论」跟「重算后的新结论」比，比的就是这个。
        """

        candidates = [
            entry
            for entry in self.steps_for(case_key)
            if entry.element == str(element)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda entry: entry.seq)

    def rule_versions(self, case_key: str) -> tuple[str, ...]:
        """这条病例在账里出现过的口径版本（按首次写入顺序，去重）。

        升版后旧结论失效——影响分析要先知道「升了几版」。
        """

        seen: list[str] = []
        for entry in self.steps_for(case_key):
            if entry.rule_version not in seen:
                seen.append(entry.rule_version)
        return tuple(seen)

    def replay_lines(self, case_key: str) -> tuple[str, ...]:
        """回放一条病例的步骤序列（人读的一行一步）。

        对应源产品 ``AgentMemory.replay()``（``memory.py:248``）——回放的是
        「当时怎么走的」，不是重新判一遍。
        """

        lines: list[str] = []
        for entry in self.steps_for(case_key):
            head = (
                f"[{entry.created_at}] #{entry.revision} {entry.element} → {entry.verdict}"
                f"（依据 {entry.basis_ref}；来源 {';'.join(entry.source_views)}；"
                f"{entry.duration_ms:.1f}ms；口径 {entry.rule_version}）"
            )
            if entry.error:
                head = f"{head}｜异常：{entry.error}"
            lines.append(head)
        return tuple(lines)

    # -- 落盘 ---------------------------------------------------------------

    def rows(self) -> list[dict[str, str]]:
        """账内所有行（按写入顺序）。"""

        return [entry.as_row() for entry in self.entries]

    def append_jsonl(self, path: str | Path) -> Path:
        """把本账**追加**写进 JSONL 文件（一行一步）。

        追加写（``open(..., "a")``）——文件里既有的行不会被重写，重跑同一批
        病例时新行接在后面，与内存账的语义一致。

        **只写没写过的行**：文件里已有最大 ``seq`` 之后的条目才会落盘，
        重复调用同一个账不会把旧行再写一遍（那会让账里凭空多出重复步骤，
        破坏「条数 = 步骤数」这条对账口径）。
        """

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = [entry for entry in self.entries if entry.seq > self._persisted_seq(target)]
        if not pending:
            return target
        with target.open("a", encoding="utf-8") as handle:
            for entry in pending:
                handle.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")
        return target

    @staticmethod
    def _persisted_seq(path: Path) -> int:
        """文件里已落盘的最大 ``seq``（文件不存在 → 0）。"""

        if not path.exists():
            return 0
        highest = 0
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return 0
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                highest = max(highest, int(payload.get("seq", 0)))
            except (TypeError, ValueError):
                continue
        return highest

    @classmethod
    def load_jsonl(cls, path: str | Path) -> "StepLedger":
        """从 JSONL 读回一个步骤账（按文件里的行序，序号重排）。"""

        source = Path(path)
        if not source.exists():
            raise StepLedgerError(f"步骤账文件不存在：{source}", "STEP_LEDGER_READ_FAILED")

        ledger = cls()
        try:
            lines = source.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise StepLedgerError(
                f"步骤账文件编码异常（{source}）：{exc}", "STEP_LEDGER_READ_FAILED"
            ) from exc

        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StepLedgerError(
                    f"步骤账文件有非法行（{source}）：{exc}", "STEP_LEDGER_READ_FAILED"
                ) from exc
            ledger.append_entry(StepEntry.from_json(payload))
        return ledger

    # -- 容器协议 -----------------------------------------------------------

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self) -> Iterator[StepEntry]:
        return iter(self.entries)


# ---------------------------------------------------------------------------
# 与判定链对接
# ---------------------------------------------------------------------------


def record_chain_result(
    ledger: StepLedger,
    result: Any,
    *,
    created_at: str = "",
) -> tuple[StepEntry, ...]:
    """把一次判定链运行的**每一步**记进步骤账。

    ``result`` 是 ``chain.runner.ChainResult``（或任何带 ``steps`` / ``case_key``
    / ``rule_version`` 属性的对象）：

    * 每步一条账（**步骤账条数 = 步骤数**）；
    * 降级步（``status == "degraded"``）照记不误——**失败也要留痕**，
      否则事后看不出「这一步当时是没判成的」；
    * 异常摘要走 :func:`scrub_secrets` 脱敏后再落账。
    """

    case_key = str(getattr(result, "case_key", ""))
    rule_version = str(getattr(result, "rule_version", ""))
    entries: list[StepEntry] = []
    for step in getattr(result, "steps", ()) or ():
        verdict = getattr(step, "verdict", None)
        error_obj = getattr(step, "error", None)
        entries.append(
            ledger.append(
                case_key=case_key,
                element=str(getattr(step, "element", "")),
                verdict=str(getattr(verdict, "verdict", "")),
                basis_ref=str(getattr(verdict, "basis_ref", "")),
                source_views=tuple(getattr(verdict, "source_views", ()) or ()),
                duration_ms=float(getattr(step, "duration_ms", 0.0) or 0.0),
                error=str(getattr(error_obj, "message", "") or "") if error_obj else "",
                rule_version=rule_version or str(getattr(verdict, "rule_version", "")),
                created_at=created_at,
                step_number=int(getattr(step, "step_number", 0) or 0),
                status=str(getattr(step, "status", "completed")),
                rule_id=str(getattr(verdict, "rule_id", "") or ""),
            )
        )
    return tuple(entries)
