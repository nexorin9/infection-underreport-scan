# 院内口径表达式沙箱（受限求值层）

> 代码位置：`src/infection_scan/checkers/sandbox.py`
> 测试位置：`tests/test_sandbox.py`
> 运维入口：`python -m infection_scan.cli expr --expr "<口径表达式>"`

---

## 1. 这一层解决什么

院感科要自己写「要素齐备口径」——哪几个字段齐了才算这条医院感染监测记录的
最小数据量齐备。口径是**业务规则**，不该让院方去改 Python 代码；但口径也绝不能
变成「随手一段脚本」：表达式一旦能 `import`、能读文件、能 `while` 循环，口径表
就变成了一个能动的后门。

所以这一层只做三件事，而且**全是「拒」**：

| 环节 | 做什么 | 拒绝时 |
|---|---|---|
| 静态体检 | 把口径解析成 AST，逐节点核对白名单 | 返回稳定错误码 + 拒绝原因 |
| 受限求值 | 只解释白名单节点，只认已注册纯函数 | 抛 `SandboxError`（带错误码） |
| 有界执行 | 步数 / 耗时 / 操作数 / 长度 / 层级五个上限 | 抛 `SandboxError`（带错误码） |

体检在**口径登记时**跑（口径表加载期），不是等到跑病例才炸。

## 2. 边界声明（重要，先看这段）

**本受限求值层不是安全边界。**

它是一道**防手滑**的闸门：挡住「口径表达式里不小心写了 `import` / `while` /
属性访问 / 赋值」这类事故，以及挡住「机器自动生成的口径越写越深、越算越久」。
它**不**承诺能抵御蓄意构造的绕过手法，也不替代以下任何一项院内管控：

- 口径表的**变更权限**（谁能改口径、改了谁审）；
- 口径表的**变更审计**（谁在什么时候把哪条口径从什么改成什么）；
- 口径表的**发布流程**（灰度、留档、回滚）；
- 服务进程本身的**运行权限与凭据管理**。

换句话说：**口径表达式是可信输入时才可信**。本产品把「口径表由院感科与信息科
共同维护、变更走院内既有流程」当作**前置条件**，而不是靠沙箱兜底。

## 3. 三条硬拒绝

| 错误码 | 拒什么 | 为什么 |
|---|---|---|
| `SANDBOX_IMPORT_FORBIDDEN` | `import os` / `from x import y` | 口径表达式不该有能力把库拉进来 |
| `SANDBOX_NAME_UNDEFINED` | 引用上下文里没有的变量 | 引用不存在的字段 = 判出来的东西没有依据 |
| `SANDBOX_FUNCTION_NOT_REGISTERED` | 调未注册函数（`open` / `eval` / `exec` 都在内） | 只有登记过的纯函数可调 |

三条都在**静态体检**与**运行期**各拦一道；运行期那三道是给「体检被绕过」的
兜底（体检结果来自口径表，运行期结果来自实际病例，两者可能不同步）。

### 拒绝绝不降级成「否」

这是本层最重要的一条纪律。口径表达式被拒时：

- `try_evaluate_expression(...)` 返回 `ok=False`、`value=None`、`error_code=<稳定码>`；
- **绝不**返回 `False`。

理由很实在：`False` 是「判为否」，`None` + 错误码是「判不出」。两者的业务后果
完全不同——「判为否」会让这条病例不进补录队列，「判不出」必须挂起交人工。把
「求值失败」写成 `False`，等于把一条本该挂起的病例静默推进去，这是比报错
难查得多的数据损坏。

因此 `SANDBOX_RESULT_NOT_BOOL` 也存在：口径表达式判出来必须是「是 / 否」，
返回别的东西（如长度）一律拒绝，不替调用方猜。

## 4. 白名单（能写什么 / 不能写什么）

**能写**（`ALLOWED_NODE_TYPES`，显式枚举）：

| 类别 | 节点 |
|---|---|
| 取值 | `Constant` / `Name` / `Load` |
| 容器 | `List` / `Tuple` / `Set` / `Dict` |
| 布尔与算术 | `BoolOp`(`And`/`Or`) / `UnaryOp`(`Not`/`USub`/`UAdd`) / `BinOp`(`Add`/`Sub`/`Mult`/`Div`/`FloorDiv`/`Mod`) |
| 比较 | `Eq` / `NotEq` / `Lt` / `LtE` / `Gt` / `GtE` / `In` / `NotIn` / `Is` / `IsNot` |
| 条件与调用 | `IfExp` / `Call`（仅限已注册函数） |
| 推导式（白名单子集） | `ListComp` / `SetComp` / `DictComp` / `GeneratorExp`（**单层**、目标为单个变量名） |
| 下标 | `Subscript` / `Slice` |

**不能写**（各有稳定错误码）：

| 不能写 | 错误码 |
|---|---|
| `import` / `from ... import` | `SANDBOX_IMPORT_FORBIDDEN` |
| 属性访问 `a.b` | `SANDBOX_ATTRIBUTE_FORBIDDEN` |
| `lambda` | `SANDBOX_LAMBDA_FORBIDDEN` |
| 赋值（含海象 `:=`） | `SANDBOX_ASSIGNMENT_FORBIDDEN` |
| f-string | `SANDBOX_FSTRING_FORBIDDEN` |
| 循环 / 异常处理 / 函数定义等语句 | `SANDBOX_NODE_NOT_ALLOWED` |
| 解包 `*` / `**` | `SANDBOX_STARRED_FORBIDDEN` |
| 异步语法 | `SANDBOX_ASYNC_FORBIDDEN` |

## 5. 有界执行的五个上限

| 上限 | 默认值 | 挡的是哪类事故 |
|---|---|---|
| `max_steps` | 2000 | 写歪的无界推导式（死循环等价物） |
| `timeout_ms` | 200 | 求值跑太久 |
| `max_operands` | 2000 | 巨型容器字面量 / 巨型推导结果 |
| `max_input_length` | 1000 | 粘贴了半篇文档进来 |
| `max_depth` | 24 | 层层套娃 |

上限可配（`SandboxPolicy`），但**不允许被调成无限**——五个上限都是必填项，
构造时不给就用默认值。

## 6. 可调用的函数（口径 DSL 标准函数表）

全部是**纯函数**：只看入参、只返回值，不读环境变量、不写文件、不发请求。注册时
必须显式声明纯度与参数个数，声明不全即拒。

| 函数 | 参数个数 | 干什么 |
|---|---|---|
| `present(v)` | 1 | 值是否取到（`None` / 空串 / 空容器都算没取到） |
| `size(v)` | 1 | 容器或字符串的条目数 |
| `contains(items, v)` | 2 | 值是否在容器内 |
| `field(item, key)` | 2 | 取字典条目的某个键（缺键返回 `None`） |
| `within(v, low, high)` | 3 | 数值或日期是否落在闭区间内 |
| `in_set(v, options)` | 2 | 取值是否在给定取值集合内（文本先归一：NFKC + 去空白 + 大小写折叠） |
| `days_between(later, earlier)` | 2 | 两个日期之间相差的整天数 |
| `any_of(items)` | 1 | 容器里是否有任一为真 |
| `all_of(items)` | 1 | 容器里是否全部为真 |
| `text_eq(a, b)` | 2 | 文本归一后是否相等 |
| `range(stop[, start[, step]])` | 1–3 | 整数区间（惰性；展开量受上面五个上限约束） |

> `text_eq` / `in_set` 先做文本归一，是为了处理院内同一件事的几种写法（全角
> 半角、前后空格、大小写）。这与 `checkers/conflict.py` 的归一规则一致：
> **写法差异不算冲突**，取值差异才算。

## 7. 示例口径（`EXPRESSION_SAMPLES`）

院感科照着改的模板，全部是**要素齐备性**口径（不是临床判断），每条都标了
依据条款号：

| 标识 | 要素 | 依据 | 表达式 |
|---|---|---|---|
| `culture-core-complete` | 培养 | 附录 A.2.2 | `present(specimen_type) and present(culture_send_date) and present(pathogen_name)` |
| `susceptibility-reported` | 培养 | 附录 A.2.2 | `present(susceptibility) and size(susceptibility) > 0` |
| `temperature-sampling-present` | 体温 | 附录 A.2.2 | `any_of([present(field(t, "value")) and field(t, "value") >= 38.5 for t in temperature])` |
| `antibiotic-status-distinguishable` | 抗菌药物 | §6.3.5 | `present(antibiotic_order) and all_of([present(field(o, "status")) for o in antibiotic_order])` |
| `operation-record-present` | 手术 | 附录 A.2.1 | `present(operation)` |
| `diagnosis-infection-present` | 诊断 | 附录 A.2.2 | `present(diagnosis) and any_of([field(d, "category") == "感染诊断" for d in diagnosis])` |

口径上下文里的变量名，就是统一结构 `CaseRecord` 的字段名（`susceptibility` /
`temperature` / `antibiotic_order` / `operation` / `diagnosis` / …）。

## 8. 怎么在命令行里试一条口径

```bash
# 看可调用函数与示例口径
python -m infection_scan.cli expr --list-functions
python -m infection_scan.cli expr --list-samples

# 只做静态体检（不求值）
python -m infection_scan.cli expr \
  --expr "present(susceptibility) and size(susceptibility) > 0" --check-only

# 拿一条真实病例事实试算
python -m infection_scan.cli expr \
  --expr "present(susceptibility) and size(susceptibility) > 0" \
  --case-file tests/samples/语料_病例事实.jsonl --case-id CORPUS-0001

# 自己给上下文
python -m infection_scan.cli expr \
  --expr "present(susceptibility)" --context '{"susceptibility": []}'
```

口径被拒时**退出码是 2**（不是 0），输出里带稳定错误码：

```
口径表达式体检
  表达式：import os
  体检：未通过（1 项问题）
  ! SANDBOX_IMPORT_FORBIDDEN 口径表达式里出现 Import 语句（表达式里出现 import（本地导入一律禁止））
```

## 9. 与上游参考实现的静态校验机制对照

| 关注点 | 上游参考实现 | 本轮 |
|---|---|---|
| 静态校验时机 | 工具注册时 | **口径登记时** |
| 校验对象 | Python 方法源码 | 口径表达式（AST） |
| 硬拒绝 | import / 未定义名 | import / 未定义名 / **未注册函数** |
| 执行上限 | 操作数上限 + 执行时长上限 | 步数 / 时长 / 操作数 / 长度 / 层级 |
| 上限触发 | 抛错 | 抛错（**带稳定错误码**） |
| 失败是否静默 | 否 | **否**（不降级成 `False`） |

对照测试在 `tests/test_sandbox.py`：共享语义组（双方都接受 / 都拒绝）逐条一致，
本轮加严组（上游放行、本轮拒绝）**单列**，不混进「一致」里充数。
