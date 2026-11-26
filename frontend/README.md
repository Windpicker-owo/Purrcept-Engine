# Purrcept Engine WebUI 前端源码

本目录包含 Purrcept Engine 本机管理与调试后台的 React 前端源码（React 19 + TypeScript + Vite 8 + 仓内固定的 `@purrcept/cel` 设计系统）。

编译后的静态资源直接输出至 [`src/purrcept_engine/app/static/`](../src/purrcept_engine/app/static/) 并随 Python wheel 一同分发，**最终用户运行时不需要安装 Node.js**。

---

## 导航与页面结构

后台采用清晰的 **8 项统一桌面导航工作台**（桌面左侧导航轨 + 主舞台 + 按需展开 Inspector；窄屏自动切换为底部 5 项标签栏 `首页 / 对话 / 记忆 / 设备 / 更多` 与抽屉），支持单主体与多主体顶部快速切换：

1. **首页**：主体实时运行状态、当前行动路径摘要、配置校验错误与模板占位符提醒横幅、桌角活页手账摘录与待处理事项入口。
2. **对话**：直接与主体发起实时聊天调试，查看思考进度，并一键跳转至本轮时间线行动详情。
3. **审查**：人工行为审查工作台（`/api/reviews*`）。按「行动 / 轮次 / 能力调用」分页查看当时收到的完整刺激（含文字、原图与音频下载）与实际执行回执，并提交「好 / 坏」评价与留言；保存后的评价直接投递给前台主脑（不经过后台自动 LLM 行为评审链条）。
4. **记忆**：暖调方格手账工作台，支持按分类筛选、全文检索、新建、在线编辑、重命名/移动、删除（带二次确认）Notebook 的 Markdown 随笔、长期记忆与技能卡；提供未保存离开确认（含浏览器关闭提醒）、支持 GFM 表格的安全富文本 Markdown 纸面预览，以及大目录截断总数提示。
5. **设备**：管理安卓手机（Purrcept Go）设置与扫码配对、QQ 连接恢复、电脑观察与最近画面预览、麦克风收音与 VAD 自动停播开关；内置**声线调音室**（FFmpeg DSP 滤镜 + 播放中保留进度的 A/B 干湿声同步对比试听）与 **Live2D 表演**（空闲自然微动、头/身/视线三轴基准偏移、默认睁眼程度与口型 Gain/Gamma/Form/Attack/Release/Gap Hold 完整滑块热更新）。
6. **记录**：合并展示只读行动时间线与后台活动（如 `subagent`），选中任意行动即可在 Inspector 中查看行动源码、输出与逐次调用回执，并一键跳转至「审查」页查看原始刺激与留下评价。
7. **用量**：按模型与时间范围（`24h` / `7d` / `30d` / `all`）统计输入/输出 Token、缓存命中率与请求延迟趋势。
8. **设置**：顶部展示配置校验错误与模板占位符可操作横幅；提供「人设与主脑 / 模型与插件 / 存储策略 / TOML 源码」四分区可视化 + 源码双模式编辑——含仅限 `kind = "decision"` 专用决策模型的快速注意下拉框（不兼容旧配置自动提示并支持一键清空）、完整模型参数（`proxy`、`supports_contents`、`input_limit`、`reasoning_effort`）、13 个内置插件模板一键添加与人类单位 `[storage]` 保留策略，基于 `tomlkit` 无损写回并自动滚动备份；同时内置 **SQLite 存储空间监控与一键清理过期数据**（`/api/storage/stats` & `/api/storage/clean`）及核心运行健康面板。

---

## 本地开发与构建

需要 **Node.js 24**：

```powershell
cd frontend
npm ci
npm run typecheck
npm test
npm run styles
npm run build
```

或从仓库根目录直接执行：

```powershell
npm ci --prefix frontend
npm run typecheck --prefix frontend
npm test --prefix frontend
npm run build --prefix frontend
```

构建脚本 [`scripts/build_web.mjs`](../scripts/build_web.mjs) 会生成 `index.html`、`panel.js`、`panel.css` 与 `purrcept.css` 到 `src/purrcept_engine/app/static/`。

---

## 浏览器端冒烟检查

在仓库根目录可运行离线浏览器检查（需要 Node 24 与系统 Edge，仅连接本地回环内存替身，不访问外网或真实模型）：

```powershell
node scripts/check_web.mjs
node scripts/check_phone_web.mjs
```

---

## 更新 `@purrcept/cel` 设计包

前端依赖仓内固定的 `frontend/vendor/purrcept-cel.tgz`（来源与校验值见 [`vendor/README.md`](vendor/README.md)），普通开发与 CI 无需上游 Design 仓库。如需同步上游新版本：

```powershell
uv run python scripts/vendor_design.py --source <Design仓库路径> --revision <完整提交哈希>
npm install --prefix frontend ./vendor/purrcept-cel.tgz
```
