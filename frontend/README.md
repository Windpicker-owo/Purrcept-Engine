# Purrcept Engine WebUI 前端源码

本目录包含 Purrcept Engine 本机管理与调试后台的 React 前端源码（React 19 + TypeScript + Vite 8 + 仓内固定的 `@purrcept/cel` 设计系统）。

编译后的静态资源直接输出至 [`src/purrcept_engine/app/static/`](../src/purrcept_engine/app/static/) 并随 Python wheel 一同分发，**最终用户运行时不需要安装 Node.js**。

---

## 导航与页面结构

后台采用清晰的 **7 项统一导航工作台**（桌面左侧导航轨 + 主舞台 + 按需展开 Inspector；窄屏自动切换为底部导航与抽屉），支持单主体与多主体顶部快速切换：

1. **首页**：主体实时运行状态、当前行动路径摘要、待处理提示与快捷状态总览。
2. **对话**：直接与主体发起实时聊天调试，查看思考进度，并一键跳转至本轮时间线行动详情。
3. **记忆**：浏览、检索、新建、重命名、删除与在线编辑 Notebook 的 Markdown 手账与技能文件，查看后台增量整理状态。
4. **设备**：管理 QQ 连接恢复、安卓手机（Purrcept Go）设置与扫码配对、电脑观察、麦克风收音与 VAD 自动停播开关、内嵌声线调音室（FFmpeg DSP 对比试听）与 Live2D 表演参数热调。
5. **记录**：合并展示只读行动时间线与后台活动（如 `subagent`），选中任意行动即可在 Inspector 中查看触发刺激、Python 行动源码、输出与逐次调用回执。
6. **用量**：按模型与时间范围统计输入/输出 Token、缓存命中率与请求延迟趋势。
7. **设置**：可视化 + TOML 源码双模式编辑角色卡、模型（含 `proxy`、`supports_contents`、`reasoning_effort` 与仅限 `kind = "decision"` 的快速注意选择器）、存储保留策略与插件配置，使用 `tomlkit` 无损写回并自动滚动备份，同时展示 SQLite 数据库体积与一键清理入口。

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
