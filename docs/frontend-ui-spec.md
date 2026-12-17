# Web UI 设计与字号规范

前端是 Vue 3 + Vite（源码 `frontend/`，产物 `src/switchboard/web/`）。全部样式集中在
`frontend/src/style.css` 一个文件里：不用预处理器、不引 UI 组件库、组件不写行内样式。
**改样式先改这张表里的数值，再改 CSS；两边必须一致。**

当前基线：2026-12-17（新增定时任务面板），Inter 可变字体 + 15px 正文基准。

---

## 1. 设计立场

五条，按优先级：

1. **浅色极简、工程风。** 不用装饰性渐变、不用卡片阴影堆叠、不用大圆角、不用图标字。
   唯一允许的"特效"是实时指示灯的光晕（`.live-dot` 的呼吸动画）。
2. **信息密度优先。** 面板之间不留灰色缝隙，只用 1px 分隔线。这样一屏能同时看清
   对话、审计、实时用电三块状态，不用来回滚动。
3. **状态用颜色说话。** 只有三档语义色（正常 / 待确认 / 失败），其余一律中性灰。
   不要引入第二套主色来表达强调。
4. **安全元素位置固定。** 急停永远在右上角且是红色，任何布局调整都不能把它挪走或缩小。
5. **数据可核对。** 时间、数值、图表轴一律用等宽数字（`tabular-nums`），避免读数跳动。

---

## 2. 字体

### 2.1 字体栈

```css
font-family: 'InterVar', -apple-system, BlinkMacSystemFont, "Segoe UI",
             "PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "Microsoft YaHei",
             sans-serif;
```

| 项 | 说明 |
|---|---|
| 拉丁字符 | **Inter**（SIL Open Font License 1.1），`frontend/src/assets/fonts/inter-latin-wght-normal.woff2`，48 KB，可变字重 100–900 |
| 中文字符 | 回落到系统无衬线：macOS PingFang SC / Windows 微软雅黑 / Linux Noto Sans SC |
| 覆盖范围 | `@font-face` 的 `unicode-range` 只声明拉丁与符号，CJK 自动走 fallback |
| 字形开关 | `font-feature-settings: 'cv05' 1, 'cv11' 1`（单层 a、直角 l） |
| 加载策略 | `font-display: swap`，字体未就绪时先用系统字体，避免首屏空白 |

**为什么不打包中文字体**：Noto Sans SC 即便子集化也是 MB 级，会让随 wheel 分发的静态产物
从几百 KB 膨胀到几 MB。中文交给系统字体，拉丁用 Inter，混排视觉上协调。

**升级字体**：替换 woff2 文件 → 同步 `@font-face` 的 `unicode-range` → 文件名带哈希由
Vite 自动生成，不需要手改引用。

### 2.2 字号阶梯

只允许出现下表里的值。新增页面/组件从下往上选档，**不要造 16px、17.5px 这类孤值**。

| 级别 | 字号 | 行高 | 典型用途 |
|---|---|---|---|
| 统计主数字 | **26px** | 1.15 | `.stat-primary .stat-v`（当前功率） |
| 统计次数字 | **19px** | 1.15 | `.stat-v` |
| 品牌标题 | **18px** | 继承 | `.brand h1` |
| 弹窗标题 | **17px** | 继承 | `.settings-head h3` |
| 基准正文 | **15px** | 1.6 | `body`、对话气泡、输入框、`.modal-card h3` |
| 面板标题 | **14px** | 继承 | `.panel-head h2` |
| 正文次要 | **14px** | 1.6 | `.modal-body`、`.toast` |
| 辅助文字 | **13px** | 1.5 | `.muted`、`.field`、`.chip`、场景按钮、`.audit-row`、`.settings-note` |
| 标签角标 | **12px** | 1.4 | `.msg .who`、`.device-meta`、`.settings-note code`、`.settings-tag` |
| 微型标签 | **11px** | 1.4–1.45 | `.live-tag`、`.stat-u`、`.stat-note`、`.chart-value em` |
| 图表轴 | **10px** | 1.2 | `.chart-axis`（配 `tabular-nums`） |

规则：

- 字号一律写 **px 绝对值**，不用 rem/em 链式缩放。整体放大/缩小只改 `html, body { font-size }` 一处。
- 数字场景（审计时间、图表轴、统计值）必须带 `font-variant-numeric: tabular-nums`。
- 字重只用两档：`400` 正文 / `600` 标题与强调（含急停按钮）。没有 700，也不要用 500。
- 行高：正文 1.6；统计数字 1.15（大字号收紧，避免数字块过高）；其余继承。

---

## 3. 颜色令牌

全部定义在 `:root`，**组件里只用 var()，不写死颜色**（状态描边的浅色除外，见下表）。

| 变量 | 值 | 用途 |
|---|---|---|
| `--bg` | `#f5f5f7` | 页面底色（零间距后主要出现在窄屏与弹窗遮罩下） |
| `--panel` | `#ffffff` | 面板、输入框、卡片底 |
| `--text` | `#1d1d1f` | 主文字；也是主按钮、用户气泡、toast 的底 |
| `--muted` | `#6e6e73` | 次要文字、字段标签、箭头。白底对比度约 5:1，满足 WCAG AA |
| `--line` | `#d2d2d7` | 分隔线、输入框边框、胶囊描边 |
| `--soft` | `#f0f0f2` | hover 底、助手气泡底、审计行内分隔线 |
| `--good` | `#1d7a3c` | 连接正常、`applied`、在线 |
| `--warn` | `#b25000` | `confirm_pending`、`unverified` |
| `--bad` | `#d70015` | 失败、`rejected`、`verify_mismatch`、急停、连接失败 |
| `--radius` | `12px` | 弹窗卡片圆角（面板已改为 0，见 §4.2） |

状态描边/底色直接用字面值，因为它们是语义色的浅色衍生，换主题时才需要一起改：

| 值 | 用在哪 |
|---|---|
| `#bfdcc8` | `.chip-ok` 绿描边 |
| `#f0c2c6` | `.chip-bad`、`.banner`、危险按钮的描边 |
| `#f0d2b3` | `.chip-warn`、天气过期徽标、`.schedule-notice.is-warn` 的橙描边 |
| `#fff5f5` | 错误气泡底、banner 底 |

**禁令**：不引入第二套主色；不用渐变做装饰（热力图图例的色阶是数据编码，不算装饰）；
不用纯黑 `#000` 与纯灰 `#808080`。

---

## 4. 布局模型

### 4.1 骨架

```text
.topbar            固定顶部，高约 57px，border-bottom；左「switchboard 电控智能体」/
                   右：连接状态 chip、设置、复位（仅急停后）、急停
.banner            仅审计降级或初始化失败时出现，通栏红色条
.layout            grid: minmax(0,1fr) | minmax(320px,380px)，gap 0，padding 0
├─ .main-column     flex column，gap 0
│  ├─ ChatPanel      .panel（标题行含：对话 · 历史会话下拉/重命名/删除 ·
│  │                 模型下拉 · 模型名 · 新会话；两组控件用 .chat-control-group 分隔）
│  ├─ SchedulePanel  .panel（标题行含：任务数/待批准/时区 · 调度器状态 chip ·
│  │                 刷新 · 规划天气任务；列表项含状态、动作参数、下次/最近执行、
│  │                 批准/续期/重新批准/取消与执行记录折叠）
│  └─ AuditPanel     .panel
└─ .analytics       flex column，gap 0，border-left，sticky top 66px
   ├─ 实时用电        .panel
   ├─ 实时热力图      .panel
   └─ 设备状态        .panel
```

### 4.2 分隔线模型（零灰缝的实现方式）

- `.panel`：无外边框、无圆角、只有 `border-bottom: 1px solid var(--line)`；
  `.main-column > .panel:last-child` 与侧栏最后一块去掉底线。
- 结果：整页是一块连续的白色工作区，模块之间只有 1px 线。
- **新增模块的规矩**：套 `.panel` 就自动获得分隔线，不要再给外层容器加 `gap` / `padding` / 圆角。
- 侧栏与主列之间用 `.analytics { border-left: 1px solid var(--line) }` 竖线分隔；
  窄屏侧栏落到下方时，改为 `border-top`。

### 4.3 响应式断点

| 断点 | 变化 |
|---|---|
| `≤1180px` | 侧栏落到主列下方，改为两列网格，竖线换成横线；侧栏不再 sticky |
| `≤960px` | 侧栏单列；对话区 `min-height 380px / max-height 54vh` |
| `≤900px` | 设置弹窗表单从两列变单列 |

验收标准：1440 与 800 宽度下 `document.body.scrollWidth ≤ innerWidth`（无横向溢出）。

---

## 5. 组件规范

| 组件 | 关键尺寸 | 说明 |
|---|---|---|
| `.panel` | 圆角 0，仅底线 1px | 见 §4.2 |
| `.panel-head` | padding `12px 16px`，标题 14px/600 | 右侧可放控件组（`.chat-head-controls`：gap 10px，右对齐、可换行） |
| `.chat-control-group` | gap 8px | 头部控件按「历史 / 模型」分组；历史下拉最大 230px，标题超长省略，`title` 显示全文；重命名/删除包在 `.chat-session-actions`，窄屏整组换行而不是把按钮文字压成竖排 |
| `.chip` | 13px，padding `3px 8px`，radius 999 | 状态胶囊；`.chip-ok` 绿、`.chip-bad` 红、默认灰 |
| `button.ghost` | padding `5px 12px`，radius 8，边框 `--line` | 次级操作；hover 底 `--soft`、字色转 `--text`；`.danger` 用 `--bad` 字色与 `#f0c2c6` 描边（删除会话） |
| 主按钮 | padding `8px 16px`，radius 8，底 `--text` 白字 | 发送、保存 |
| `.estop` | padding `7px 16px`，radius 8，底 `--bad`，600 | 位置固定右上，不参与折叠 |
| `.scene` | padding `4px 12px`，radius 999，13px | 场景快捷胶囊，hover 底 `--soft` |
| 输入框 | padding `6–9px`，radius 8，边框 `--line` | 聚焦时 `border-color: --muted`；另有 2px outline 供键盘导航 |
| `.msg` | max-width 92%，气泡 radius 10，padding `9px 12px` | 助手 `--soft` 底；用户 `--text` 底白字；错误 `#fff5f5` 底红字 |
| `.sql-result` | 边框 `--line`，radius 10，白底 | `/sql` 结果块；头部 `--soft` 底，左侧 12px 语句、右侧 11px 耗时（tabular-nums） |
| `.sql-table` | 13px，表头 12px/600 | 与审计/状态同一套分隔线；数值列 `tabular-nums` 右对齐，`NULL` 用 `--muted`；最多 200 行、340px 内滚动 |
| `.audit-row` | grid `68px | 1.4fr | 1fr | 90px`，13px，行底线 `--soft` | 时间列 `tabular-nums`；"what/why" 单行省略 |
| `.schedule-row` | grid `minmax(0,1fr) auto`，gap 10px，行底线 `--soft` | 任务名 14px/600，元信息 12px，时间 `tabular-nums`；执行记录折叠 11px summary + 12px 行；窄屏单列 |
| `.toast` | 底部居中，底 `--text`，radius 8，14px | 2.6s 自动消失；`.bad` 变红 |
| `.modal` | 遮罩 `rgba(29,29,31,.28)`，z-index 50 | 确认 / 模拟 / 设置三层互斥，靠 `v-if` 控制 |
| `.modal-card` | 宽 `min(520px, 100vw-40px)`，radius 12，padding 18 | 确认与模拟弹窗 |
| `.settings-card` | 宽 `min(880px, 100vw-32px)`，`max-height 90vh` | 设置弹窗；内部卡片手风琴，一次只展开一张 |

### 5.1 设置弹窗的信息分组

字段顺序固定，不要随意打散：

```text
连接     kind / model / base_url / 密钥环境变量名 / API Key
参数     max_tokens / temperature / timeout_s / max_tokens 字段名
兼容     supports_tools / supports_tool_choice / strict_tools / system 角色
附加     extra_headers（JSON，textarea）
操作     测试连接 / 保存 / 清除已存密钥 / 删除
结果     探测结果行（绿=连通，红=失败，含耗时与 tools 是否发送）
```

---

## 6. 状态与语义色

| 场景 | 表现 |
|---|---|
| 连接状态 | `.chip-ok`「已连接」/ `.chip-bad`「连接失败」/ 默认灰「连接中」 |
| 审计状态 | `applied` 绿；`rejected` / `verify_mismatch` / `failed` 红；`unverified` / `confirm_pending` 橙 |
| 审计降级 | 通栏 `.banner`，红底红字，说明"落盘端未接受记录，操作仍会执行" |
| 急停 | 红底白字；触发后出现「复位」ghost 按钮 |
| 定时任务 | 批准状态 chip：`approved` 绿、`pending_approval` / `needs_reapproval` 橙、取消/过期中性灰；调度器未运行橙 chip + 正文提示；执行结果 `成功` 绿、`失败`/`需重新批准` 红、`跳过`/`错过` 橙；急停闩锁下批准按钮禁用 |
| 实时指示灯 | `.live-dot` 绿点 + 2.4s 呼吸光晕，仅表示采样在跑，不表示设备健康 |
| 探测结果 | 成功绿字，失败红字，均带具体原因或耗时 |
| 鉴权 | 顶栏**不提供** token 输入框（个人本机场景不需要）。非本机部署时由 localStorage 的 `switchboard.token` 预置，或由反向代理注入 `Authorization`，见 `docs/ops-runbook.md` §5 |

---

## 7. 可访问性

- 键盘：`:focus-visible` 统一 `outline: 2px solid rgba(29,29,31,.45)`，`offset 2px`。
- 动效：`@media (prefers-reduced-motion: reduce)` 把全局动画压到 0.01ms。
- 对比度：正文 `--text` on `#fff` 约 16:1；辅助 `--muted` 约 5:1，均满足 WCAG AA。
- 提示文字用原生 `title`，不自绘 tooltip。
- 表单控件全部有可见 `<label>` 文本，不靠 placeholder 当标签。

---

## 8. 改前检查清单

- [ ] 新颜色是否复用了令牌（除状态浅色描边外不新增字面值）
- [ ] 新字号是否落在 §2.2 的阶梯上
- [ ] 新模块是否套了 `.panel`、没有再往容器加 gap
- [ ] 多列内容是否在 800px 下不挤压（尤其设置弹窗、模型控制行）
- [ ] 数字是否需要 `tabular-nums`
- [ ] `npm run build` 后确认 `web/assets/` 里仍有 `inter-*.woff2`
- [ ] 1440 / 800 两档截图各看一次，`scrollWidth ≤ innerWidth`
