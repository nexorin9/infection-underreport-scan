# 配色对比度实测

由 `scripts/check_contrast.py` 生成（开发期工具，非产品功能）。浅色板取 `tokens.css` 的 `:root`，深色板取 `@media (prefers-color-scheme: dark)` 的覆盖值 —— 深色板只覆盖部分令牌，其余按 CSS 实际行为从浅色板继承。

- 实测配对数：**38**（['dark', 'light'] 套色板）
- 不达标：**0** 处（全部达标）

## dark 色板

| 用途 | 前景 | 背景 | 对比度 | 门槛 | 结论 |
|------|------|------|--------|------|------|
| 正文 / 卡片底 | `--color-text` #E7ECF1 | `--color-surface` #182027 | 13.86:1 | 4.5:1 | PASS |
| 正文 / 页面底 | `--color-text` #E7ECF1 | `--color-page` #10151A | 15.44:1 | 4.5:1 | PASS |
| 辅助说明 / 卡片底 | `--color-text-secondary` #A7B3BE | `--color-surface` #182027 | 7.72:1 | 4.5:1 | PASS |
| 辅助说明 / 页面底 | `--color-text-secondary` #A7B3BE | `--color-page` #10151A | 8.60:1 | 4.5:1 | PASS |
| 主按钮文字 / 主色实底 | `--color-on-primary` #06121F | `--color-primary` #5B9BFF | 6.80:1 | 4.5:1 | PASS |
| 危险按钮文字 / 危险实底 | `--color-on-danger` #1A0A08 | `--color-danger` #F97066 | 6.91:1 | 4.5:1 | PASS |
| 警告按钮文字 / 警告实底 | `--color-on-warning` #1A1004 | `--color-warning` #FDB022 | 10.19:1 | 4.5:1 | PASS |
| 成功按钮文字 / 成功实底 | `--color-on-success` #06170E | `--color-success` #47CD89 | 9.12:1 | 4.5:1 | PASS |
| 信息文字 / 信息浅底 | `--color-info` #5B9BFF | `--color-info-soft` #16283F | 5.38:1 | 4.5:1 | PASS |
| 危险文字 / 危险浅底 | `--color-danger` #F97066 | `--color-danger-soft` #2B1512 | 6.18:1 | 4.5:1 | PASS |
| 警告文字 / 警告浅底 | `--color-warning` #FDB022 | `--color-warning-soft` #2A1D0A | 8.92:1 | 4.5:1 | PASS |
| 成功文字 / 成功浅底 | `--color-success` #47CD89 | `--color-success-soft` #0E2419 | 8.06:1 | 4.5:1 | PASS |
| 主色文字 / 主色浅底 | `--color-primary` #5B9BFF | `--color-primary-soft` #16283F | 5.38:1 | 4.5:1 | PASS |
| 正文 / 次级面板底 | `--color-text` #E7ECF1 | `--color-surface-muted` #212A33 | 12.24:1 | 4.5:1 | PASS |
| 辅助说明 / 次级面板底 | `--color-text-secondary` #A7B3BE | `--color-surface-muted` #212A33 | 6.81:1 | 4.5:1 | PASS |
| 焦点环 / 页面底 | `--color-ring` #7DB0FF | `--color-page` #10151A | 8.33:1 | 3.0:1 | PASS |
| 焦点环 / 卡片底 | `--color-ring` #7DB0FF | `--color-surface` #182027 | 7.47:1 | 3.0:1 | PASS |
| 控件描边 / 卡片底 | `--color-border-strong` #7B8894 | `--color-surface` #182027 | 4.54:1 | 3.0:1 | PASS |
| 控件描边 / 页面底 | `--color-border-strong` #7B8894 | `--color-page` #10151A | 5.06:1 | 3.0:1 | PASS |

## light 色板

| 用途 | 前景 | 背景 | 对比度 | 门槛 | 结论 |
|------|------|------|--------|------|------|
| 正文 / 卡片底 | `--color-text` #1A1F24 | `--color-surface` #FFFFFF | 16.60:1 | 4.5:1 | PASS |
| 正文 / 页面底 | `--color-text` #1A1F24 | `--color-page` #F7F8F8 | 15.60:1 | 4.5:1 | PASS |
| 辅助说明 / 卡片底 | `--color-text-secondary` #5B6670 | `--color-surface` #FFFFFF | 5.87:1 | 4.5:1 | PASS |
| 辅助说明 / 页面底 | `--color-text-secondary` #5B6670 | `--color-page` #F7F8F8 | 5.51:1 | 4.5:1 | PASS |
| 主按钮文字 / 主色实底 | `--color-on-primary` #FFFFFF | `--color-primary` #175CD3 | 5.99:1 | 4.5:1 | PASS |
| 危险按钮文字 / 危险实底 | `--color-on-danger` #FFFFFF | `--color-danger` #B42318 | 6.57:1 | 4.5:1 | PASS |
| 警告按钮文字 / 警告实底 | `--color-on-warning` #FFFFFF | `--color-warning` #B54708 | 5.43:1 | 4.5:1 | PASS |
| 成功按钮文字 / 成功实底 | `--color-on-success` #FFFFFF | `--color-success` #067647 | 5.69:1 | 4.5:1 | PASS |
| 信息文字 / 信息浅底 | `--color-info` #175CD3 | `--color-info-soft` #EFF8FF | 5.57:1 | 4.5:1 | PASS |
| 危险文字 / 危险浅底 | `--color-danger` #B42318 | `--color-danger-soft` #FEF3F2 | 6.05:1 | 4.5:1 | PASS |
| 警告文字 / 警告浅底 | `--color-warning` #B54708 | `--color-warning-soft` #FFFAEB | 5.20:1 | 4.5:1 | PASS |
| 成功文字 / 成功浅底 | `--color-success` #067647 | `--color-success-soft` #ECFDF3 | 5.40:1 | 4.5:1 | PASS |
| 主色文字 / 主色浅底 | `--color-primary` #175CD3 | `--color-primary-soft` #EFF8FF | 5.57:1 | 4.5:1 | PASS |
| 正文 / 次级面板底 | `--color-text` #1A1F24 | `--color-surface-muted` #EFF2F3 | 14.75:1 | 4.5:1 | PASS |
| 辅助说明 / 次级面板底 | `--color-text-secondary` #5B6670 | `--color-surface-muted` #EFF2F3 | 5.21:1 | 4.5:1 | PASS |
| 焦点环 / 页面底 | `--color-ring` #175CD3 | `--color-page` #F7F8F8 | 5.63:1 | 3.0:1 | PASS |
| 焦点环 / 卡片底 | `--color-ring` #175CD3 | `--color-surface` #FFFFFF | 5.99:1 | 3.0:1 | PASS |
| 控件描边 / 卡片底 | `--color-border-strong` #6B7780 | `--color-surface` #FFFFFF | 4.59:1 | 3.0:1 | PASS |
| 控件描边 / 页面底 | `--color-border-strong` #6B7780 | `--color-page` #F7F8F8 | 4.31:1 | 3.0:1 | PASS |
