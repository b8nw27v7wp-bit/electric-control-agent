# Web 前端 Vue 3 + Vite 重构计划

## 1. 目标与边界

把现有原生 HTML/CSS/JavaScript 单页迁移为 **Vue 3 + TypeScript + Vite**，解决
`app.js` 中手动 DOM 构造、事件绑定和全局状态耦合的问题。

本次是纯技术栈重构，不是 UI 改版：

- 页面布局、CSS、文案、配色、字号、间距和响应式规则保持原样。
- 现有 `/api/*` 请求路径、请求体、响应解释和 FastAPI 路由保持不变。
- 不引入 UI 组件库、Vue Router、Pinia 或后端新依赖。
- 不增加设备写路径；所有写操作仍只调用现有 HTTP API，由 `CommandGateway` 执行。
- 不把真机、真模型或现场验收标记为已完成。

回滚基线为 Git 提交 `24dffc6`；原版不另建长期备份副本。

## 2. 目录与构建约定

```text
frontend/                    # Vue 源码与前端测试
├── src/
│   ├── components/          # 按现有页面区域拆组件
│   ├── composables/         # API、轮询和页面状态
│   ├── types.ts             # 与现有 HTTP 响应对应的类型
│   ├── App.vue
│   ├── main.ts
│   └── style.css            # 原样迁移
├── tests/
├── package.json
└── vite.config.ts

src/switchboard/web/         # Vite 构建产物，由 FastAPI 托管
├── index.html
└── assets/
```

- Vite `base` 固定为 `/static/`，构建目录为 `src/switchboard/web/`。
- 开发服务器把 `/api` 代理到本机 FastAPI；生产仍由 FastAPI 同源提供页面和 API。
- 构建产物随 Python 包分发，运行 `switchboard serve` 不要求目标机器安装 Node.js。
- `node_modules/`、前端缓存不进版本库；锁文件进版本库。

## 3. 行为迁移清单

| 区域 | 必须保持的行为 |
|---|---|
| 初始化 | 依次读取模型、场景、设备状态和审计；初始化失败显示连接失败与告警条 |
| 模型 | 默认模型选中、key 状态提示；切换模型后清空 session，下一条消息新开会话 |
| Token | 使用 `localStorage` 的 `switchboard.token`；所有 API 请求带 Bearer token |
| API | JSON 请求；默认 20 秒超时；非 2xx 提取 `detail`；不自动重放写请求 |
| 对话 | 用户/助手/错误消息样式、空状态、新会话和 Echo 回复流程不变 |
| 场景 | 直接调用场景 API，不经过模型；结束后刷新状态和审计 |
| 二次确认 | 展示点位、目标值和原因；token 顺序提交；逐条显示真实回执，不静默重试 |
| 设备状态 | 每秒轮询；上一次请求未结束时跳过本次；保留 quality、单位、连接与 poller 状态 |
| 审计 | 每 4 秒轮询，最新 30 条倒序显示，保留拒绝原因、详情和各状态颜色 |
| Mock | 初值写入、离线、下一次回读不变、异常码和写入计数均可操作 |
| 急停 | 点击后直接 `POST /api/estop`，不弹确认、不调用 LLM、不经过前端队列 |
| 急停结果 | 只按回执 status 报告；请求失败明确提示物理急停或 `switchboard stop` |
| 复位 | 只有 halted 时显示；复位只调用 `/api/resume`，不自动解除其他安全规则 |
| 提示 | banner、modal、toast 的显示和隐藏语义不变 |

## 4. 执行步骤

1. **固化基线**：保存桌面与窄屏截图，记录 Git 基线和现有接口行为。
2. **搭建工程**：建立 Vue 3、TypeScript、Vite、Vitest 配置和 API 类型。
3. **组件迁移**：拆为顶栏、对话、设备状态、审计、确认弹窗、Mock 弹窗和提示组件；
   用响应式状态替代手动 DOM 操作，CSS 原样迁移。
4. **后端接入**：调整静态产物打包规则和文档，保持 FastAPI 对外路由不变。
5. **自动验证**：运行前端单测、TypeScript 检查、Vite 构建，以及 pytest、ruff、mypy、selftest；
   构建 wheel 检查静态资源确实入包。
6. **页面验收**：通过真实 FastAPI 服务检查桌面/窄屏截图；实际走通模型切换、对话、新会话、
   场景、Mock 故障注入、急停与复位；二次确认用低风险可控配置或 API 夹具验证。

## 5. 完成标准

- `npm run test`、`npm run build` 全绿。
- 原有 Python 测试和质量门全部通过。
- 构建后的 wheel 包含 `web/index.html` 与哈希静态资源。
- 1440×1000 与 800×1000 下布局与基线一致，无横向溢出、遮挡或空白资源。
- 对话、场景、确认、状态/审计轮询、Mock、急停/复位均按真实响应显示，不以按钮点击代替结果验收。
- 文档明确 Node.js 只用于前端开发/重新构建，普通 Python 运行不需要 Node.js。

## 6. 执行结果

已完成源码迁移、FastAPI 静态产物接入、打包规则与运维文档更新：

- `npm run test`：5 个测试文件、24 项测试全部通过（含后续右侧分析栏的遥测与图表工具）。
- `npm run build`：TypeScript/Vue 类型检查与 Vite 构建通过；`npm audit` 为 0 个漏洞。
- `scripts/check.py --full`：pytest 244 项、ruff、mypy、selftest 9/9 全部通过。
- 实际构建 wheel 并读取内容，确认 `web/index.html`、哈希 JS 与 CSS 均已入包。
- 通过真实 FastAPI 服务核对 1440×1000 与 800×1000 页面：三区完整，窄屏单列，无横向溢出。
- 浏览器实际走通对话、新会话、模型切换、回家场景、Mock 初值、离线/恢复、
  回读故障与异常码按钮、急停 9 个输出回读确认及复位。
- 使用本机脚本化 OpenAI 兼容端点触发真实 `CF-pump` 策略：确认弹窗展示点位和原因，
  提交真实 token 后回执 `applied`、水泵回读为开、审计出现确认记录。这不是厂商真模型冒烟。
- 使用要求 Bearer token 的真实服务验证：未授权时页面显示失败，输入 token 并刷新后恢复；
  测试后已清空 token。
- 浏览器验收使用临时配置并关闭审计落盘，没有写入现有 `audit/audit.jsonl`。

真机、真实串口、8h 稳定性与厂商真模型验收仍保持原有未完成状态。
