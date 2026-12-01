# 设计规范 · 医院感染监测漏报筛查系统

> 硬约束：`uis/UI_BASELINE.md`（令牌先行 / 一屏一个主角 / 七态齐备）
> 令牌真源：`web/static/tokens.css`（唯一）→ `web/static/tokens.json`（同源镜像，Python 侧取色）
> 图标真源：`web/static/vendor/lucide/`（本地 SVG，不用 CDN，不用 emoji）
> 机检：`python3 cf_ui_ref.py --audit <项目根>`

---

## 一、三条不可谈判

| 条目 | 本项目的落法 |
|------|--------------|
| **令牌先行** | 颜色 / 字号 / 间距 / 圆角 / 阴影 / 时长一律走 `web/static/tokens.css` 的变量；界面代码里除 `0`、`1px`、`100%` 外无裸值。`scripts/sync_tokens.py` 负责 CSS → JSON 单向生成，`tests/test_tokens_consistency.py` 负责防漂移。 |
| **一屏一个主角** | 主屏唯一主角是**候选表格**（左栏，占最大视觉宽度）。中栏判定链进度带（五要素方块）与右侧证据卡是配角，页头只留筛选与「本周漏报率」读数位。每屏只允许一个 primary 按钮：满数据态是证据卡的「确认并上报」，空态是「手动导入一份回报文件」。 |
| **七态齐备** | 每个交互元素具备：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错。核查类产品的现场是「数据脏、接口抖、用户点错」，只做默认态等于只做了演示。 |

---

## 二、色板

### 2.1 中性层（先建灰阶）

| 令牌 | 值 | 用途 |
|------|----|------|
| `--color-page` | `#F7F8F8` | 页面底，比纯白柔和，长时间盯屏不刺眼 |
| `--color-surface` | `#FFFFFF` | 卡片 / 表格底 |
| `--color-surface-muted` | `#EFF2F3` | 次级面板、表头底、禁用底 |
| `--color-surface-sunken` | `#E9EDEE` | 凹陷区（代码块、只读文本区） |
| `--color-border` | `#E3E7EA` | 1px 分隔线（装饰性 hairline） |
| `--color-border-strong` | `#6B7780` | 输入框 / 控件描边（对白底 **4.59:1**，满足 WCAG 1.4.11 的 3:1） |
| `--color-text` | `#1A1F24` | 主文字，不用纯黑 |
| `--color-text-secondary` | `#5B6670` | 说明、时间、来源 |
| `--color-text-placeholder` | `#98A2AC` | 仅 placeholder 与禁用文字 |
| `--color-text-inverse` | `#FFFFFF` | 深底上的文字 |

### 2.2 主色（一个）

| 令牌 | 值 | 用途 |
|------|----|------|
| `--color-primary` | `#175CD3` | 主按钮、选中态、当前判定步、焦点环 |
| `--color-primary-hover` | `#1449A8` | 主色元素悬停 |
| `--color-primary-active` | `#123C89` | 主色元素按下 |
| `--color-primary-soft` | `#EFF8FF` | 选中行底、当前步底 |
| `--color-primary-border` | `#B2DDFF` | 浅色描边、chip 边框 |
| `--color-on-primary` | `#FFFFFF` | 主色底上的文字（**5.99:1**） |

主色取深蓝（基线第四节：多数医院为深青或深蓝）。**主色只出现在主按钮、选中态、关键数据、焦点环**，不给主色配大面积背景。

### 2.3 语义四色（状态专用，不得挪作装饰）

| 语义 | 令牌 | 值 | 场景 | 对白底对比度 |
|------|------|----|------|--------------|
| danger | `--color-danger` | `#B42318` | 违规、失败、必须处理（写回失败、来源冲突） | 6.57:1 |
| warning | `--color-warning` | `#B54708` | 待确认、临界（要素缺失、待补录） | 5.43:1 |
| success | `--color-success` | `#067647` | 通过、已闭环（要素齐备、已上报） | 5.69:1 |
| info | `--color-info` | `#175CD3` | 提示、说明（口径待确认、依据条款链接） | 5.99:1 |

每个语义色另配 `-soft`（底色）、`-border`（描边）、`-hover` 三档；soft 底上的文字对比度分别为 danger 6.05 / warning 5.20 / success 5.40 / info 5.57，全部 ≥ 4.5:1。**不加第五个语义色。**

### 2.4 判定结论四值 → 颜色映射

判定结论不是装饰色，绑定在语义层：

| 结论 | 含义 | 颜色令牌 | 图标 | 说明文案 |
|------|------|----------|------|----------|
| `complete` | 五要素齐备 | `--color-verdict-complete`（success） | `circle-check` | 要素齐备 |
| `missing` | 某要素在所有来源中均缺失 | `--color-verdict-missing`（warning） | `circle-alert` | 缺 N 项要素 |
| `conflict` | 同要素多来源取值不一致 | `--color-verdict-conflict`（danger） | `triangle-alert` | 来源冲突 |
| `undetermined` | 证据不足以判定（拒判） | `--color-verdict-undetermined`（中性 `#5B6670`） | `circle-help` | 不可判定 |

`undetermined` 刻意用**中性灰**而不是 info 蓝：拒判是「不下判断」，不该看起来像一条判断结论；也把彩色留给真正的结论。

**颜色不单独承载含义（WCAG 1.4.1）**：每个状态块一律「颜色 + Lucide 图标 + 文字」三重表达。

### 2.5 候选状态 → 颜色映射

| 状态 | 颜色 | 图标 |
|------|------|------|
| `draft` 候选草稿 | 中性 `--color-text-secondary` | `file-clock` |
| `confirmed` 已确认 | success | `badge-check` |
| `reported` 已上报 | info | `send` |
| `pending` 写回失败待重投 | danger | `hourglass` |
| `rejected` 已驳回 | 中性 | `x` |
| `returned` 退回补录 | warning | `rotate-ccw` |
| `withdrawn` 已撤回 | 中性 | `undo-2` |

---

## 三、字体层级

```
--font-sans: -apple-system, BlinkMacSystemFont, "PingFang SC",
             "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei",
             system-ui, sans-serif;
--font-mono: ui-monospace, "SF Mono", Menlo, Consolas, "Courier New", monospace;
```

中文字体不联网加载（院内网通常出不去）。Mac 落到苹方，Windows 落到微软雅黑。

| 令牌 | 值 | 用途 |
|------|----|------|
| `--text-2xs` | `0.6875rem`（11px） | 辅助标记、单位、轴标签 |
| `--text-xs` | `0.75rem`（12px） | 表头、标签、辅助说明 |
| `--text-sm` | `0.8125rem`（13px） | 表格正文、紧凑列表 |
| `--text-base` | `0.875rem`（14px） | 正文、表单、按钮 |
| `--text-lg` | `1rem`（16px） | 区块标题、强调正文 |
| `--text-xl` | `1.25rem`（20px） | 页面内小节标题 |
| `--text-2xl` | `1.625rem`（26px） | 页面主标题 |
| `--text-3xl` | `2rem`（32px） | 概览数字（本周漏报率读数） |

- 行高：标题 `--leading-tight 1.25` / 正文 `--leading-normal 1.5` / 表格 `--leading-table 1.35` / 数字卡片 `--leading-number 1.1`。
- 字重只用 `--font-weight-regular 400` / `medium 500` / `semibold 600`；700 以上在中文里会糊。
- **字号一律 rem**，不用 px（尊重浏览器字号偏好）。
- 数值列一律 `font-variant-numeric: var(--font-numeric)`（`tabular-nums`）：住院天数、耗时 ms、候选条数、漏报率、病例键。
- 禁止：正文小于 12px；全大写或加宽字距做强调；给含文字的元素设固定高度。

---

## 四、间距栅格

以 4 为基数，8 为主格。

| 令牌 | 值 | 用途 |
|------|----|------|
| `--space-1` | `0.25rem`（4px） | 图标与文字间距 |
| `--space-2` | `0.5rem`（8px） | 相邻控件、紧凑单元格 |
| `--space-3` | `0.75rem`（12px） | 表单行内间距 |
| `--space-4` | `1rem`（16px） | 卡片内边距、常规区块间距 |
| `--space-5` | `1.25rem`（20px） | 宽松卡片内边距 |
| `--space-6` | `1.5rem`（24px） | 区块之间、页面左右留白 |
| `--space-8` | `2rem`（32px） | 大区块之间 |
| `--space-10` | `2.5rem`（40px） | 页面顶部留白 |

页面结构：左侧栏 `--layout-sidebar-width 240px` 固定，内容区自适应，最大宽 `--layout-content-max-width 1280px` 居中。

---

## 五、圆角、阴影与控件尺寸

| 令牌 | 值 | 用途 |
|------|----|------|
| `--radius-sm` | `4px` | 标签、chip |
| `--radius-md` | `6px` | 按钮、输入框 |
| `--radius-lg` | `8px` | 卡片 |
| `--radius-xl` | `12px` | 模态 |
| `--radius-pill` | `999px` | 状态胶囊 |
| `--radius-full` | `50%` | 圆形头像 / 要素方块 |

| 令牌 | 值 | 用途 |
|------|----|------|
| `--shadow-card` | 两层极轻阴影 | 卡片（靠 hairline + 轻阴影分层，不靠大色块） |
| `--shadow-raised` | `0 4px 12px` | 浮层、下拉 |
| `--shadow-overlay` | `0 12px 32px` | 模态 |
| `--shadow-focus` | `0 0 0 3px` 焦点光晕 | 焦点态的第二层 |

控件高度三档：`--control-height-sm 32px` / `md 36px` / `lg 44px`；图标尺寸 `--icon-size-sm 14px` / `md 16px` / `lg 20px`。

---

## 六、组件四态与七态写法

### 6.1 按钮

```css
.btn {
  height: var(--control-height-md);
  padding: 0 var(--space-4);
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border-strong);
  background: var(--color-surface);
  color: var(--color-text);
  font-size: var(--text-base);
  font-weight: var(--font-weight-medium);
  transition: background-color var(--dur-1) var(--ease-move),
              transform var(--dur-1) var(--ease-move);
}
.btn:hover { background: var(--color-surface-muted); }              /* 悬停 */
.btn:active { transform: translateY(1px); }                        /* 按下位移 1px */
.btn:focus-visible {                                            /* 焦点可见 */
  outline: var(--focus-width) solid var(--color-ring);
  outline-offset: var(--focus-offset);
  box-shadow: var(--shadow-focus);
}
.btn:disabled,
.btn[aria-disabled="true"] {                                     /* 禁用 */
  color: var(--color-text-placeholder);
  background: var(--color-surface-muted);
  cursor: not-allowed;
  transform: none;
}
.btn-primary { background: var(--color-primary); color: var(--color-on-primary); border-color: var(--color-primary); }
.btn-primary:hover { background: var(--color-primary-hover); }
```

- 主按钮每屏最多一个（`btn-primary`）。
- 按下时位移 1px 并收紧阴影 —— 最低成本的「按下去有反应」。
- **禁止 `outline: none` 了事**；焦点环 `2px solid var(--color-ring)` + `offset 2px`（对相邻底色 5.63:1，满足 1.4.11）。

### 6.2 输入框与筛选器

```css
.input {
  height: var(--control-height-md);
  border: 1px solid var(--color-border-strong);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font-size: var(--text-base);
  padding: 0 var(--space-3);
}
.input::placeholder { color: var(--color-text-placeholder); }
.input:focus-visible { outline: var(--focus-width) solid var(--color-ring); outline-offset: var(--focus-offset); }
.input[aria-invalid="true"] { border-color: var(--color-danger); }
.input-error { color: var(--color-danger); font-size: var(--text-xs); }  /* 错误提示就近显示 */
```

label 常驻在输入框上方，**不用 placeholder 当 label**；错误提示就近显示在字段下方，写清「错在哪、怎么改」。

### 6.3 七态落点

| 状态 | 表现 | 用在哪 |
|------|------|--------|
| 默认 | `--color-surface` + hairline | 所有按钮、输入、表格行 |
| 悬停 | `--color-surface-muted` 底 / `--color-primary-hover` | 按钮、表格行（`--dur-2`） |
| 按下 | `translateY(1px)` + 阴影收紧 | 按钮 |
| 焦点可见 | 2px 主色描边 + 2px 偏移 + 光晕 | **全部**可交互元素 |
| 禁用 | 占位文字色 + muted 底 + `not-allowed` | 状态不允许的动作（如未确认时的「写回」） |
| 加载 | `loader-circle` 图标旋转 + 「判定中」文字 | 判定链推送、按钮提交中 |
| 空 / 错 | 空态给下一步动作；错态给错误码 + 修复建议 | 候选表格、证据卡 |

---

## 七、表格写法（核查类产品的主界面）

```css
.table-wrap { overflow: auto; max-height: 60vh; }
.table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: var(--text-sm); }
.table thead th {
  position: sticky; top: 0; z-index: var(--z-sticky);
  height: var(--table-header-height);
  background: var(--color-surface-muted);
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  text-align: left;
  border-bottom: 1px solid var(--color-border);
}
.table tbody td {
  height: var(--table-row-height);
  border-bottom: 1px solid var(--color-border);
  line-height: var(--leading-table);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;      /* 长文本截断并挂 title */
}
.table tbody tr:hover { background: var(--color-surface-muted); transition: background-color var(--dur-2) var(--ease-move); }
.table tbody tr[aria-selected="true"] { background: var(--color-primary-soft); box-shadow: inset 3px 0 0 var(--color-primary); }
.table .num { text-align: right; font-variant-numeric: var(--font-numeric); }
```

- 表头粘性固定（`position: sticky`），行高 36px（可点击行 44px），表头 40px。
- 行悬停高亮 180ms；**选中态用左侧 3px 主色条**，与悬停态可区分（不只靠底色）。
- 数值列右对齐 + `tabular-nums`；长文本截断挂 `title`。
- 超过 200 行分页（默认 50 行/页），不一次渲染。
- 空态不写「暂无数据」，给下一步动作：主按钮「手动导入一份回报文件」，副文案说明把检验科 xlsx 丢进 `inbox/` 或配置只读视图。

---

## 八、动效

| 令牌 | 值 | 用途 |
|------|----|------|
| `--dur-1` | `120ms` | 按钮、开关、勾选 |
| `--dur-2` | `180ms` | 悬停、展开、tooltip、判定链方块点亮 |
| `--dur-3` | `240ms` | 面板、抽屉、弹窗、当前判定步呼吸 |
| `--dur-4` | `320ms` | 路由切换、视图过渡 |

缓动：入场 `--ease-enter cubic-bezier(.2,.8,.2,1)`，出场 `--ease-exit cubic-bezier(.4,0,1,1)`，位移 `--ease-move ease-in-out`。

**只在这三处用动效**（超过三处即视为装饰）：

1. 判定链当前步描边呼吸 —— `--dur-3`，仅当前正在跑的那个要素方块，`opacity` + `outline`；
2. 右侧证据面板进出 —— `--dur-3`，`transform: translateX(≤24px)` + `opacity`；
3. 路由 / 视图切换 —— `--dur-4`，优先 CSS View Transitions，退化时用 `opacity`。

表格行悬停用 `--dur-2` 的背景色过渡（属「悬停」档，不是独立动效点）。

**禁止**：无限循环装饰动画；动 `width` / `height` / `top` / `left`（改 `transform` 与 `opacity`）；用动效掩盖加载慢；位移超过 24px。

### 降级策略

```css
@media (prefers-reduced-motion: reduce) {
  :root { --dur-1: 0ms; --dur-2: 0ms; --dur-3: 0ms; --dur-4: 0ms; }
}
```

降级后判定链当前步改用**静态实线描边 + 文字「正在判定」**表达 —— 状态不靠动画承载。降级块写在 `tokens.css` 末尾，令牌层归零时长后全站自动跟随，不需要逐个组件写覆盖。

---

## 九、图标

- 库：**Lucide**（ISC），本地固化到 `web/static/vendor/lucide/`，**不用 CDN**（院内网出不去）。
- 共 43 个图标，覆盖判定四值、五要素、候选状态、操作、取数来源、依据与视图七类；清单与许可见 `web/static/vendor/lucide/NOTICE.md`。
- SVG 统一 `viewBox="0 0 24 24"`、`fill="none"`、`stroke="currentColor"`，**不含色值字面量**；颜色由 CSS 侧 `stroke: currentColor` 继承令牌。
- 尺寸随字号走：`--icon-size-sm 14px` / `md 16px` / `lg 20px`；图标与文字并排留 `--space-1` 间距。
- **emoji 不得作图标**（基线第五节；机检 `EMOJI_ICON` 会拦）。

---

## 十、对比度实测

| 组合 | 对比度 | 判定 |
|------|--------|------|
| 主文字 `#1A1F24` / 白底 | 16.60:1 | 通过（需 ≥4.5） |
| 次要文字 `#5B6670` / 白底 | 5.87:1 | 通过 |
| 主文字 `#1A1F24` / 页面底 `#F7F8F8` | 15.60:1 | 通过 |
| 按钮文字 `#FFFFFF` / 主色 `#175CD3` | 5.99:1 | 通过 |
| danger `#B42318` / 白底 | 6.57:1 | 通过 |
| warning `#B54708` / 白底 | 5.43:1 | 通过 |
| success `#067647` / 白底 | 5.69:1 | 通过 |
| info `#175CD3` / 白底 | 5.99:1 | 通过 |
| 语义色 / 对应 soft 底 | 5.20 ~ 6.05:1 | 通过 |
| 焦点环 `#175CD3` / 页面底 | 5.63:1 | 通过（需 ≥3） |
| 控件描边 `#6B7780` / 白底 | 4.59:1 | 通过（需 ≥3） |
| 占位文字 `#98A2AC` / 白底 | 2.59:1 | 仅用于 placeholder 与禁用态，不承载信息 |

---

## 十一、与自动生成草案的差异

`design-system/default/tokens.css` 的自动生成草案（seed：sky 主色、Outfit / Work Sans 英文字体栈、无语义四色、无圆角阴影时长）已按基线第二至第六节整体改写：

| 项 | 草案 | 改写后 |
|----|------|--------|
| 主色 | `#0284C7`（天蓝）+ `on-primary: #000000` | `#175CD3` 深蓝 + `on-primary: #FFFFFF`（对比度 5.99:1） |
| 页面底 | `#F0F9FF`（大面积浅蓝） | `#F7F8F8` 中性灰白 |
| 语义四色 | 仅 destructive 一色 | danger / warning / success / info 各含 hover / soft / border 三档 |
| 字体 | Outfit / Work Sans（英文） | 中文系统栈 + 等宽栈，不联网加载 |
| 字号 | 无阶梯 | 8 级阶梯（rem，基数 14） |
| 间距 | 7 档 | 8 档 4/8 栅格 |
| 圆角 / 阴影 / 时长 / 焦点环 | 缺失 | 全部补齐 |
| 降级 | 无 | `prefers-reduced-motion` 时长归零 |

改写后 `design-system/default/tokens.css` 与 `tokens.json` 由 `scripts/sync_tokens.py --mirror` 与 `web/static/` 下的真源保持一致，不手工维护副本。

---

## 十二、验收清单

- [x] 令牌文件存在：`web/static/tokens.css`、`web/static/tokens.json`（同源镜像）
- [x] 源码中裸色值 0 处（令牌文件之外）；`tests/test_tokens_consistency.py` 持续回归
- [x] 没有 emoji 充当图标（本地 Lucide SVG，43 个）
- [x] 每个可交互元素有焦点可见样式 —— 骨架阶段已全覆盖（按钮 / 输入 / 下拉 / 顶栏入口 / 表格行 / 跳转链接）；任务 15 / 44 / 45 新增控件时须同步补
- [x] Web 端有 `prefers-reduced-motion` 降级块（令牌层归零，全站跟随；`app.css` 另有组件级降级：骨架屏与判定步不再呼吸）
- [x] 表格数值列 `tabular-nums`（`--font-numeric` 令牌已就位）
- [ ] 截图齐备：1440 / 1024 / 768 / 390 四视口 + 空 / 错 / 加载态 —— **骨架阶段已用真实浏览器渲染落 7 张**（`docs/screenshots/skeleton-*.png`，见该目录 README）；真实数据下的交付级截图由任务 16 采集
- [x] 对比度抽检：正文与按钮文字均 ≥ 4.5:1（见第十节）
- [ ] README「概念 / 实测对照」引用真实截图 —— 任务 48 补全

---

## 十三、视觉骨架落地（任务 3）

骨架文件：`web/static/index.html` + `web/static/app.css` + `web/static/app.js`。
只搭结构与七态，**不接业务接口**；候选数据、判定链、证据卡的真实数据由任务 15 / 44 / 45 接入。

### 13.1 页面结构

```
顶栏（56px）：品牌标识 · 三入口导航（判定队列 / 漏报候选 / 上报台账）· 事件流指示 · 写回失败计数 · 角色
页头：标题 + 一句说明 │ 科室 / 监测月份筛选 │ 本周漏报率读数位（口径与条款号注明）
工作区三栏：
  左（1fr，主角）  候选表格：工具条（搜索 / 状态筛选 / 导入回报文件）+ 表格 + 空 / 错 / 加载三态
  中（11rem）      判定链进度带：诊断 → 培养 → 手术 → 抗菌药物 → 体温
  右（17.5rem）    要素级证据卡：结论四值 + 缺失要素 + 来源视图 + 耗时 + 四个确认动作
```

### 13.2 七态落点（骨架已全部实现）

| 状态 | 骨架里的落点 | 实现方式 |
|------|--------------|----------|
| 默认 | 所有按钮、输入、表格行 | `--color-surface` + hairline |
| 悬停 | 按钮 / 顶栏入口 / 表格行 / 结论徽标 | 背景过渡 `--dur-2` |
| 按下 | 按钮 | `transform: translateY(1px)` |
| 焦点可见 | 按钮 / 输入 / 下拉 / 顶栏入口 / 表格行 / 跳转链接 | `outline: 2px solid var(--color-ring)` + 2px 偏移 + 光晕 |
| 禁用 | 「撤回」按钮（候选未确认时不可撤回）、未接入的顶栏入口 | 占位文字色 + muted 底 + `not-allowed` + `aria-disabled` + `title` 说明原因 |
| 加载 | 候选表格体 | 骨架屏（不透明度脉冲）+ 区域 `aria-busy="true"` |
| 空 / 错 | 候选表格区 | 空态给下一步动作与唯一主按钮；错态给稳定错误码 + 期望列 vs 实际列 + 修复建议 |

### 13.3 状态切换机制

`body[data-view-state]` 取 `ready / loading / empty / error` 四值，与 `app.js` 的
`setViewState()` 一一对应；`?state=loading|empty|error` 可直接预览三态（骨架审阅与截图采集用）。
**可见性由显式隐藏规则决定**（`body[data-view-state="X"] [data-state="Y"]`），
不用「默认隐藏再打开」——`.state-block` 自身的 `display:flex` 会盖过同特异度的隐藏规则。

### 13.4 响应式四档

| 视口 | 布局 | 表格列 |
|------|------|--------|
| ≥1201 | 三栏并排（表格 / 判定链 / 证据卡） | 9 列全显示 |
| 1025–1200 | 同上，顶栏品牌名退场 | 9 列 |
| 769–1024 | 证据卡折到表格下方占满整行 | 隐藏住院次数 / 病原体 / 依据条款号 → 6 列 |
| 391–768 | 单列：判定链转横向五格置顶 → 表格 → 证据卡 | 隐藏科室 / 缺口要素 → 4 列 |
| ≤390 | 同上，顶栏导航只留图标 | 只留病例键 / 判定结论 / 状态 → 3 列 |

四档均**无页面级横向滚动**（采集脚本逐档断言 `scrollWidth ≤ innerWidth`），
表格用 `table-layout: fixed` + 长文本 `text-overflow: ellipsis` + `title` 提示。

### 13.5 与视觉目标卡的已知差距

`docs/concepts/视觉目标卡.md` 描述的是**目标**形态（左侧 240px 固定导航栏、
中栏候选表格、右栏 320px 证据卡、进度带在内容区上方横排）。骨架阶段改为
**顶栏导航 + 中栏竖排判定链**，理由是：左侧栏会吃掉 1024 档的表格宽度，
而判定链竖排能把最大宽度让给主角表格。差距如实记录在
`docs/screenshots/README.md`，README 的「概念 / 实测对照」小节须照此标注。

---

## 十四、深色模式与降级（任务 47）

### 14.1 深色模式：只换令牌，不换界面

深色不是「另一套界面」，是同一套界面的**另一组色值**。做法是在
`web/static/tokens.css` 末尾加一个 `@media (prefers-color-scheme: dark)` 块，
覆盖中性层与语义四色；界面代码引用的都是 `var(--color-*)`，覆盖令牌即整站生效，
不会出现「某个按钮在深色下还是白底黑字」的漏改。

三条约束：

1. 文字 / 背景对比度 ≥ 4.5:1（WCAG 1.4.3），焦点环与控件描边 ≥ 3:1（WCAG 1.4.11）
   —— 由 `scripts/check_contrast.py` **逐对实测**，不靠眼睛；
2. 语义四色仍是**同一套语义**（成功还是绿、危险还是红），只是换成在深底上
   够亮的那一档；判定四值 → 颜色的映射关系不变；
3. `--color-on-*` 是「实底上的文字」：浅色实底配深字，不是白字。

深色块**不进** `tokens.json` 镜像 —— 导出的周报 / CSV 是要打印、要贴进材料
的文档，一律用浅色那一套。

实测结论（`python scripts/check_contrast.py`，38 对 = 2 套色板 × 19 对）：

| 色板 | 配对数 | 最低文字对比 | 最低非文本对比 | 结论 |
|------|--------|--------------|----------------|------|
| light | 19 | 5.20:1（警告文字 / 警告浅底） | 4.31:1（控件描边 / 页面底） | 全部达标 |
| dark | 19 | 5.38:1（信息文字 / 信息浅底） | 4.54:1（控件描边 / 卡片底） | 全部达标 |

完整逐对表见 `docs/CONTRAST.md`（`python scripts/check_contrast.py --out docs/CONTRAST.md`）。

### 14.2 降级：减少动态效果

`prefers-reduced-motion: reduce` 时 `--dur-1` 至 `--dur-4` **归零**（不是减半），
骨架屏与判定链当前步另有组件级降级：不再靠呼吸与脉冲承载状态，改用
「静态实线描边 + 文字『正在判定』」表达 —— 状态不能只活在动画里。

### 14.3 视觉验收脚本

`scripts/audit_ui.py` 静态扫描 `web/static/`：裸色值 / 裸 px 字号 / 裸 px 间距 /
emoji 图标 / 缺 `:focus-visible` 的可交互元素 / 缺降级块 / `outline:none` 无替代。
**不通过以退出码 1 结束**，可当 CI 闸门用。

扫描器**自己也要被测**：一个永远返回「0 命中」的扫描器和一个真在扫的扫描器，
在干净项目上表现一模一样。因此脚本自带 `--self-test`：用**确定违规**的合成样本
（裸色值 / 裸 px 字号 / 裸 px 间距 / 字面 emoji / 无焦点环的按钮 / 缺降级块）
逐条断言「确实被报出来」，且合法值（`0` / `1px` / `100%`）**不被误报**。

---

## 十五、视觉验收结论（状态 × 视口）

### 15.1 七态 × 四视口实测

采集命令：`python scripts/capture_ui_states.py`（真语料 → 真判定链 → 真服务 →
真浏览器渲染）。**七态逐个用真实触发**截出来：悬停是真 `hover`、按下是真
`mouse.down()` 不松手、焦点是真按 Tab 键走出来的（脚本化 `.focus()` 不保证
命中 `:focus-visible`，那样截出来的图没有焦点环）、加载是把页面里的 `fetch`
变慢 2.6 秒、错是**真的把服务停掉**再取数。

| 状态 | 1440 | 1024 | 768 | 390 | 结论 |
|------|------|------|-----|-----|------|
| 默认（满数据） | `states-01` | `states-02` | `states-03` | `states-04` | 四档均无页面级横向滚动；768 收为 4 列、390 收为 3 列，徽标完整不裁 |
| 加载 | `states-05` | — | — | `states-06` | 骨架屏 + `aria-busy="true"`；漏报率读数位显示「—」而不是 0 |
| 空 | `states-07` | — | `states-08` | `states-09` | 空态带下一步动作，不是一张空表 |
| 错 | `states-10` | — | — | `states-11` | 稳定错误码 `SERVER_UNREACHABLE` + 一句人话 + 院方可执行的动作 + 重试 |
| 悬停 | `states-12` | — | — | — | 悬停底色**真的变了**（脚本比对悬停前后计算底色） |
| 按下 | `states-13` | — | — | — | 位移 1px + 底色再深一档 |
| 焦点可见 | `states-14` | — | — | `states-15` | 2px 主色焦点环 + 2px 偏移；脚本读计算样式断言 `outline-style: solid`，不可见即报错 |
| 禁用 | `states-16` | — | — | `states-17` | 四个动作按钮全部 `aria-disabled="true"`，各带 `title` 说明为什么不能点 |

（`—` 表示该状态在窄档与宽档表现同一套代码路径，未重复截；对应断言仍在脚本里跑。）

截图逐张说明见 `docs/screenshots/README.md` 的「七态 × 四视口」一节。

### 15.2 焦点态逐项复核

遍历 `web/static/index.html` 里**每个**可交互元素（顶栏三入口 / 待重投告警条 /
筛选器与输入框 / 刷新与重试 / 分页上下页 / 四个确认动作 / 导出按钮 / 折叠控件 /
表格行 / 跳转链接），逐个核对是否有 `:focus-visible` 规则命中：

- 覆盖口径与浏览器实际匹配一致 —— 该元素身上的**类、元素名或 id** 只要有一个
  出现在带 `:focus-visible` 的选择器里就算有焦点环；
- 焦点环**必须画得出来** —— 只声明 `outline` 而不写 `outline-width` / `outline-color`
  等于没画，脚本逐条比对规则体里有没有 `outline` 或 `box-shadow`；
- 本轮**修掉一处真缺口**：`.skip-link:focus-visible` 原本只把跳转链接「滑进
  视野」，没画焦点环 —— 键盘用户仍看不见自己停在哪，现已补上焦点环。

### 15.3 降级复核

| 项 | 结论 | 怎么验的 |
|----|------|----------|
| 减少动态效果 | 四档时长归零；骨架屏与判定步改静态表达 | `tests/test_ui_visual_audit.py` 断言降级块覆盖四档且全为 `0ms` |
| 深色模式 | 38 对逐对实测全部达标（最低 4.54:1） | `python scripts/check_contrast.py` |
| 代码层纪律 | 裸色值 0 / 裸 px 字号 0 / 裸 px 间距 0 / emoji 0 / 缺焦点环 0 | `python scripts/audit_ui.py`（含 `--self-test` 自证非恒真） |
| 编排层体检 | `cf_ui_ref.py --audit` 0 error / 0 warn | 编排层工具 |
