# Purrcept Engine 贡献指南

欢迎参与 Purrcept Engine 的开发与维护！为了让代码库对开源使用者和协作者都足够清晰、易读、好改，请在提交代码前阅读以下准则（完整维护宪章见 [`AGENTS.md`](AGENTS.md)）。

## 1. 工程哲学：克制、直观、说人话

1. **拒绝过度工程**：
   - **优先复用标准库与成熟生态**：本地配置、JSON 与数据校验直接使用 Python 标准库、Pydantic 与 `tomlkit`，不手写冗余的包装层或深度扫描器。
   - **避免无意义的中间抽象**：只有一个具体实现的内部模块直接依赖具体类或函数，不要预先发明空壳 `Protocol` 或 `*Port` 文件。
   - **保留可排查的报错信息**：配置错误指出具体字段、行列号与修复建议；运行异常保留脱敏后的原始错误详情与堆栈，仅对 `api_key`、`access_token`、`Authorization`、`Bearer`、`sk-*` 等明确凭据脱敏，严禁静默 `pass` 吞错。
2. **保持单向分层边界**：
   - 依赖方向严格为 `app -> domain / infrastructure / plugins`，`domain` 不反向导入 `app`、`infrastructure`、具体插件或模型 SDK，`plugins` 之间不跨包私自耦合（由 `tests/test_architecture.py` 自动守护）。
3. **保持适度内聚**：
   - 让核心主链路（刺激入站 → 注意评估 → 主脑思考 → 隔离执行 → 记忆沉淀）顺着代码就能看懂，不把连贯逻辑机械拆成零碎小文件。

## 2. 注释与 Docstring 规范

1. **第一句话直奔主题**：
   - 模块、类和公开方法使用简洁自然的中文说明，公开 API 采用 Google 风格 Docstring（按需包含 `Args:`、`Returns:`、`Raises:`）。
   - 删除千篇一律的防御性套话（如“实例字段构造后不可重新赋值”、“不借用外部资源”等），仅在确实存在非直观并发或生命周期边界时用简短 `Note:` 点明原因。
2. **注意模型协议文本**：
   - `CapabilityDeclaration`、前台工具方法与 Pydantic `Field(description=...)` 的说明会直接进入发给模型的工具描述；改动后请用 `uv run purrcept-engine catalog` 核对效果。
3. **行内注释只写 Why**：解释为什么这么做，不复述代码字面意思。

## 3. 代码风格与类型检查

- **Strict Pyright**：保持 `typeCheckingMode = "strict"` 零错误，不用随意 `Any` 或无理由 `# type: ignore` 绕过类型边界。
- **Ruff 静态检查与格式化**：行宽上限 100 字符；异步函数中不要直接做同步磁盘读写（统一走 `asyncio.to_thread` 或 `Store` 队列）。
- **Git 提交信息**：使用简洁自然的中文，讲清改了什么以及为什么改。

## 4. 提交前本地验证

```powershell
uv sync --locked --all-groups --all-extras
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
uv run python -m pytest -q
uv run ruff check src tests examples scripts
uv run ruff format --check src tests examples scripts
uv run pyright
uv run python -m compileall -q src tests examples scripts
```

若修改了前端 `frontend/`，请一并验证并重新构建静态产物（见 [`frontend/README.md`](frontend/README.md)）：

```powershell
npm ci --prefix frontend
npm run typecheck --prefix frontend
npm test --prefix frontend
npm run styles --prefix frontend
npm run build --prefix frontend
```
