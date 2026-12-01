# 界面视觉验收静态扫描报告

本报告由 `scripts/audit_ui.py` 生成（开发期工具，非产品功能）。它只覆盖**代码层**：裸色值 / 裸字号 / 裸间距 / emoji 图标 / 焦点环覆盖 / 降级块在位。视口与七态的**实测**由 `scripts/capture_ui_states.py`（真浏览器渲染）负责，两张结论在 `docs/DESIGN.md` 的验收小节合成总表。

- 扫描目录：`web/static`
- 扫描文件数：4
- 结论：**全部通过（0 error）**

## 检查项

| 检查项 | 说明 | 命中 |
|--------|------|------|
| BARE_COLOR | 裸色值（令牌之外） | PASS 0 |
| PX_FONT_SIZE | 裸 px 字号 | PASS 0 |
| PX_SPACING | 裸 px 间距 | PASS 0 |
| EMOJI_ICON | emoji 当图标 | PASS 0 |
| MISSING_FOCUS_VISIBLE | 可交互元素缺 :focus-visible | PASS 0 |
| NO_REDUCED_MOTION | 缺减少动态效果降级 | PASS 0 |
| NO_COLOR_SCHEME | 缺深色适配 | PASS 0 |
| OUTLINE_NONE_WITHOUT_FOCUS | outline:none 无焦点环替代 | PASS 0 |

## 逐项结论

全部检查项 0 命中，无待修项。
