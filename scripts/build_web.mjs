/** 将工作台编译成 web.py 白名单中的固定资源，安装 wheel 时无需 Node.js。 */
import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const engine = fileURLToPath(new URL("../", import.meta.url));
const dependencies = path.join(engine, "frontend/node_modules");
const { build } = await import(pathToFileURL(path.join(dependencies, "vite/dist/node/index.js")).href);
const output = path.join(engine, "src/purrcept_engine/app/static");

await build({
  configFile: false,
  root: path.join(engine, "frontend"),
  base: "/",
  build: {
    outDir: output,
    emptyOutDir: true,
    cssCodeSplit: false,
    rolldownOptions: {
      // 这是完整浏览器客户端，依赖的 React Server Component 标记不影响其语义。
      // 只过滤这一已知提示；其它构建诊断仍正常输出并阻止真实错误被掩盖。
      onLog(level, log, defaultHandler) {
        if (log.code === "MODULE_LEVEL_DIRECTIVE" && log.message.includes("use client")) return;
        defaultHandler(level, log);
      },
      output: {
        entryFileNames: "panel.js",
        codeSplitting: false,
        assetFileNames: "panel.css",
      },
    },
  },
});

const indexPath = path.join(output, "index.html");
const html = await readFile(indexPath, "utf8");
await writeFile(indexPath, html.replace(/\r+\n/g, "\n").replaceAll('"/panel.', '"/assets/panel.'));

// 构建器保留依赖中的CSS模板空白；当前产物的纯空白行只在该模板中，
// 移除行上的水平空白不改变CSS规则，也让静态产物通过仓库diff检查。
const scriptPath = path.join(output, "panel.js");
const script = await readFile(scriptPath, "utf8");
await writeFile(scriptPath, script.replace(/^[\t ]+$/gm, ""));
