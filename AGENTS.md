# AGENTS.md — biliup 开发与审查指南

本文件面向在本仓库工作的编程 Agent 与代码审查 Agent。所有规范均基于本仓库实际架构与历史事故沉淀，执行任何改动前必须遵守。

---

## 1. 项目架构总览

本仓库是一个多语言混合 Monorepo，由 4 个相对独立又存在契约耦合的子系统构成：

| 子系统 | 路径 | 技术栈 | 职责与产物 |
|---|---|---|---|
| **Web UI（前端）** | `app/`, `package.json`, `next.config.js` | Next.js 15 (App Router, `output: 'export'`), Semi Design (`@douyinfe/semi-ui`), SWR, TypeScript | 静态导出到 `out/`，再由 `pnpm run build` 清空并同步到 `biliup/web/public` 供 Python 后端托管 |
| **Python 核心与后端** | `biliup/`, `pyproject.toml`, `tests/` | Python `>= 3.11`, `aiohttp`, SQLAlchemy 2 + SQLite (WAL) + Alembic, `yt-dlp`, `streamlink` | 录播调度引擎、平台插件、弹幕录制、上传器、YouTube Challenge/PO Token 工具链、Web API（默认端口 `19159`） |
| **Rust Workspace** | `Cargo.toml`, `crates/` | Rust（`crates/*` 使用 `edition = "2024"`，`tauri-app/src-tauri` 使用 `edition = "2021"`）, PyO3 `0.30` (`abi3-py311`), Maturin | `crates/stream-gears` 编译为 Python 原生扩展（`pyproject.toml` 通过 Maturin 打包）；`crates/biliup` 与 `crates/biliup-cli` 为独立 Rust 核心库与 CLI/Server |
| **桌面端壳** | `tauri-app/` | Vite 6, React 18, TypeScript, Tauri v2 | 独立依赖树与构建链，与根目录 Next.js 前端隔离 |

关键入口与边界文件：
- **Python 入口与生命周期**：`biliup/__main__.py`（CLI / Unix Daemon / Windows 前台运行 / 启动恢复与 SIGTERM 清理）、`biliup/app.py`（`EventManager` 双线程池、`PluginInfo`、下载派发状态）、`biliup/handler.py`、`biliup/engine/`（`download.py`, `upload.py`, `sync_downloader.py`, `event.py`）。
- **Web API 与鉴权**：`biliup/web/__init__.py`（`/v1/*`、`/api/*`、`/static/*` 短时 HMAC-SHA256 签名令牌、托管 `biliup/web/public`）、`biliup/web/aiohttp_basicauth_middleware.py`。
- **数据库**：`biliup/database/db.py`、`biliup/database/models.py`、`biliup/database/migration/`（SQLite 文件默认位于 `data/data.sqlite3`）。
- **前端根布局与配置面板**：`app/layout.tsx` + `app/client-layout.tsx`（全站唯一 `'use client'` 根布局壳）、`app/lib/protected-layout.tsx`、`app/lib/auth-context.tsx`、`app/dashboard/page.tsx`、`app/ui/plugins/*.tsx`。

---

## 2. 依赖升级与运行时对齐红线（血泪教训）

> **历史事故背景**：将 `next` 从 `14.x` 升级至 `15.5.29` 时，`package.json` 中仍写着 `react: ^18.3.1`、`@douyinfe/semi-ui: ^2.75.0`（锁在 `2.77.1`）。因 Next.js 15 App Router 强制通过内部编译别名将浏览器端 `react` / `react-dom` 指向内置 **React 19**（移除 `ReactDOM.findDOMNode`、`ReactDOM.render`、`ReactDOM.unmountComponentAtNode`），导致 `tsc`、`lint`、`next build` 全部绿灯，但上线后全站所有 `Select` / `Popconfirm` 点外部崩溃无法收起，且 `Toast` / `Notification` / `Modal.confirm` 崩溃（甚至阻断登录页 `router.push('/')`）。

凡涉及前端框架或依赖升级，**必须**执行以下硬约束：

1. **严禁只看 `package.json` 判断运行时版本**
   - Next.js 15+ App Router 会忽略 `package.json` 中的 `react@18`，强制使用 `next/dist/compiled/react(-dom)`（React 19）。
   - 审查或升级框架主版本时，必须核对框架**实际内置的运行时版本**以及 `pnpm-lock.yaml` / `node_modules` 中重度 UI 库（`@douyinfe/semi-ui`、`react-use`、`react-json-tree`、`qrcode.react` 等）的**真实解析版本**，禁止仅凭 `peerDependencies` 或 `package.json` 范围放行。
2. **Semi Design 与 React 19 适配约束**
   - `@douyinfe/semi-ui` 必须保持支持 React 19 统一适配的版本（`>= 2.95.1`，推荐最新 `2.x`）；**不要**更换包名为 `@douyinfe/semi-ui-19`。
   - `app/client-layout.tsx` 必须在 `'use client'` 之后、**所有 `@douyinfe/semi-ui` 导入之前**保留：
     ```tsx
     import '@douyinfe/semi-ui/react19-adapter'
     ```
   - 保持 `tsconfig.json` 中 `"moduleResolution": "bundler"`，确保 subpath exports 解析正常。
3. **禁止把“框架大版本升级”塞进大型业务 PR**
   - `next`、`react`、`@douyinfe/semi-ui`、`SQLAlchemy`、`aiohttp`、`pyo3` 等核心底座跨大版本升级必须拆为独立 PR，避免在数万行业务 diff 中掩盖兼容隐患。
4. **绝不把“静态构建绿灯 + 首屏不白屏”当成前端验收通过**
   - 默认导入后做属性访问（如 `ReactDOM.findDOMNode(...)`、`ReactDOM.render(...)`）在 `tsc`（尤其是声明类型滞后时）和 `next build` 阶段均**不会报错**。
   - 凡修改前端依赖、根布局或公共 UI 组件，必须完成**真实浏览器交互冒烟**并监听 Console / `pageerror`（详见第 6 节）。
5. **保持根目录前端与 `tauri-app/` 依赖隔离**
   - 根 `package.json` 服务于 Next.js WebUI；`tauri-app/package.json` 服务于 Vite + Tauri 桌面壳。修改一侧依赖时不要误改另一侧。

---

## 3. 前端（Next.js Static Export）开发规范

- **纯静态导出限制**：`next.config.js` 开启了 `output: 'export'`，页面由 Python `aiohttp` 直接静态托管。禁止引入依赖 Node 运行时的特性（Server Actions、Next.js API Routes、动态服务端渲染等）。
- **包管理器与构建产物同步/忽略**：
  - 根目录前端与 `tauri-app/` 统一使用 **`pnpm`** 管理依赖（不要混用 `npm` 或生成 `package-lock.json`），两者的 `pnpm-lock.yaml` 保持独立隔离。
  - `pnpm run build` 会执行 `next build`、在清空旧 `biliup/web/public` 后同步 `out/`，并在拷贝完成后自动删除 `.next` 与 `out`，避免历次构建的废弃 chunk 与增量缓存越攒越多。本地联调 Python WebUI 前，务必先执行 `pnpm run build` 刷新 `biliup/web/public`；日常需要清理轻量前端缓存（保留 `biliup/web/public` 与 Rust `target/`）运行 `pnpm run clean:cache`，需要回收 Rust/PyInstaller/Tauri 重型产物（`target/`、`build/`、`dist/` 等，仍保留 `biliup/web/public`）运行 `pnpm run clean:heavy`，需连同 `biliup/web/public` 一并清空时运行 `pnpm run clean`。
  - `.gitignore` 已忽略 `.next`、`out`、`biliup/**/public` 与 `package-lock.json`，**禁止**强制 `git add -f` 提交构建产物；`pnpm-lock.yaml` 受 Git 追踪（`!pnpm-lock.yaml`），改动 `package.json` 后必须同步更新并提交对应目录的 `pnpm-lock.yaml`。
- **前后端契约对齐**：新增或修改全局/平台配置项时，必须同步核对以下位置字段名、类型与默认值是否一致：
  - 后端：`biliup/config.py`、`biliup/web/__init__.py`、`public/config.yaml`、`public/config.toml`
  - 前端：`app/dashboard/page.tsx`、`app/ui/plugins/*.tsx`、`app/ui/OverrideModal.tsx`、`app/ui/TemplateFields.tsx`、`app/ui/TemplateModal.tsx`

---

## 4. Python 后端、并发、数据库与安全规范

- **SQLite WAL 与进程 Fork 安全**：
  - 启动初始化访问数据库后，在 `daemon.start()` / `restart()` fork 前必须确保 `engine.dispose()` 释放连接池（参见 `biliup/__main__.py`），防止父子进程共享 SQLite WAL 句柄导致数据库损坏。
  - 备份/替换 `data/data.sqlite3` 前必须确保无其他活跃写入进程，完成 `PRAGMA wal_checkpoint(TRUNCATE)` 并切回 `journal_mode=DELETE` 校验后再操作文件；如需在线热备份，应使用 SQLite Backup API（参见 `biliup/database/db.py`）。
  - 注意 `.gitignore` 忽略了 `biliup/database/migration/versions/*.py`，改动表结构或迁移脚本前先核对现有迁移机制。
- **状态隔离与并发安全**：
  - 禁止将不可 JSON 序列化的对象（如 `set`、锁对象、文件句柄）塞入 `event_manager.context` 或 `config`，否则会导致 `/v1/status` 序列化 500 或配置重载丢失（参考 `biliup/app.py` 中模块级 `pending_download_urls` 做法）。
  - 下载派发与上传文件列表检查必须通过 `NamedLock` 串行化，且耗时/阻塞操作不得直接阻塞 `asyncio` 主事件循环（使用 `asyncio.to_thread` 或线程池）。
  - `biliup/web/__init__.py` 中处理 B 站请求必须使用单次请求隔离的 `_bili_client()`（带连接/读超时）与 `_load_cookies_from_file()`，禁止在并发请求中污染全局 `config.data['user']`。
- **鉴权与安全边界**：
  - 启用 `--password` 时，所有受保护管理接口（`/api/`、`/url-status`、`/v1/`、`/bili/`）必须受 `basic_auth_middleware` 保护，`/ws/logs` 必须保留独立的 Basic Auth 校验（支持 `Authorization` 请求头及 `?authorization=` 查询参数），`/static/` 媒体访问仅允许合法鉴权或未过期的单文件 HMAC-SHA256 签名令牌（`verify_static_token`）；未设置密码时允许匿名访问（参见 `biliup/web/__init__.py`）。无论哪种模式，均严禁引入路径穿越、越权文件类型暴露或鉴权绕过。
  - 外部子进程（`ffmpeg`、`mesio`、PO Token 服务、`yt-dlp` 覆盖更新等）必须具备超时、退出清理与异常恢复逻辑，并兼容 Windows 与 Linux。

---

## 5. Rust / PyO3 与版本发版规范

- **PyO3 边界**：修改 `crates/stream-gears/src/` 的导出函数或参数签名时，必须同步检查 Python 调用方（`biliup/plugins/stream_gears.py`、`biliup/web/__init__.py` 等）并确保兼容 `abi3-py311`。
- **自动化发版与版本单一事实源**（详见 `.github/RELEASING.md`）：
  - 根目录 `package.json`（`name: "biliup"`）是唯一 SemVer 版本源；`pnpm run version-packages` 会通过 `.github/scripts/sync-version.mjs` 自动同步 `crates/stream-gears/Cargo.toml`、`tauri-app/*`、`Cargo.lock`、`CHANGELOG.md`、`docs/content/docs/guide/CHANGELOG.md` 和 `app/changelog.generated.json`。
  - **禁止**在普通功能/修复 PR 中手改版本号或 `app/changelog.generated.json`；只需遵循 Conventional Commits（`feat:` / `fix:` / `chore:` 等）。
  - `crates/biliup` 与 `crates/biliup-cli` 保持独立版本号，不受根同步脚本管控。
- **CI 分层触发机制**：
  - **轻量校验 CI（`.github/workflows/check.yml`）**：在面向 `dev-1.0.7` / `master` 的普通 PR（自动跳过 `changeset-release/*`）按改动路径自动运行，也支持在任意分支通过 `workflow_dispatch` 手动触发（`gh workflow run check.yml --ref <branch> -f scope=<all|rust|python|frontend|scripts>`），负责 Rust 编译测试（`cargo check/test --workspace --exclude tauri-app`）、Python `pytest`（含 `maturin develop` 编译 `stream_gears`）、前端 `tsc/lint/build` 以及 `.github/scripts/` 单测。
  - **全平台构建与发版 CI（`.github/workflows/ci.yml` / `.github/workflows/build-release.yml`）**：默认**不会**在普通 PR 或分支 push 时执行，仅在推送 `v*` tag（或手动 `workflow_dispatch`）时触发全平台 wheel 与 Windows 桌面端安装包构建发布。

---

## 6. 变更前后的云端与本地验证清单

> **缓存控制原则**：为了避免本地反复生成数 GB 的 Rust `target/` 编译缓存，**改动 Rust 代码后默认不要在本地执行 `cargo` / `maturin` 编译**，优先推送分支交给云端 `.github/workflows/check.yml` 完成编译与单测，并通过 `gh run watch` / `gh pr checks` 查看结果与错误日志。仅在用户明确要求本地编译排查时才在本地执行，且验证完毕后必须运行 `pnpm run clean:heavy` 清理 `target/`。

按本次改动涉及的模块选择对应验证方式：

### Rust / PyO3（改动 `crates/`, `Cargo.toml`, `Cargo.lock`）— 默认走云端校验
推送当前分支后触发云端轻量校验（或打开 PR 自动触发）：
```bash
git push -u origin <branch>
gh workflow run check.yml --ref <branch> -f scope=rust
# 若同时改了 PyO3 导出或 Python 调用方，使用 -f scope=all（或同时跑 python）
gh run watch
```
> 仅在用户明确要求本地编译时执行 `cargo check --workspace` / `cargo test --workspace`，验证结束后立即执行 `pnpm run clean:heavy` 清理 `target/`。

### 前端（改动 `app/`, `package.json`, `next.config.js`, `tsconfig.json`）
本地（`pnpm run build` 完成后会自动清理 `.next` 与 `out`，不留存量缓存）或云端 `check.yml`（`scope=frontend`）：
```bash
pnpm exec tsc --noEmit
pnpm run lint
pnpm run build
```
**交互冒烟必查项**（改动依赖、布局、表单或 UI 组件时，需在真实浏览器中打开 DevTools Console / 监听 `pageerror`，断言 **0 个未捕获异常**）：
1. `/dashboard` 展开「下载插件（`downloader`）」等 `Form.Select`，**点击页面空白处** → 下拉框必须立即收起（仅测试“点选某一项”不够）。
2. 打开 `OverrideModal` / `TemplateModal` 内的 `Form.Select` 及 `Popconfirm`（如 `AvatarCard` 删除确认）、`/job` 的 `AutoComplete` → 点击外部均正常收起。
3. 触发一次 `Toast.success` / `Toast.error`（如保存配置、登录校验）和 `Notification.error` → 弹窗正常显示且不阻断后续逻辑（特别是 `/login` 登录成功后的 `router.push('/')`）。

### Python 后端（改动 `biliup/`, `tests/`, `pyproject.toml`）
本地运行单测（纯 Python 不产生 `target/` 缓存），或推送后由云端 `check.yml`（`scope=python`）结合最新 `stream_gears` 全量验证：
```bash
pytest tests
# 或针对改动模块运行对应测试集，例如：
pytest tests/test_p0_p1_fullstack_fixes.py tests/test_pr2_web_auth.py
```

### 发布脚本（改动 `.github/scripts/`）
本地或云端 `check.yml`（`scope=scripts`）：
```bash
node --test .github/scripts/*.test.mjs
```

---

## 7. 代码审查 Agent 必查清单

审查本仓库 PR 时，除了业务逻辑外，必须额外核查：
1. **依赖与隐式运行时对齐**：`package.json` / `pnpm-lock.yaml` 中前端框架（尤其是 `next`）与 UI 库（`@douyinfe/semi-ui`）是否匹配框架真实内置的 React 版本；`app/client-layout.tsx` 顶部的 `@douyinfe/semi-ui/react19-adapter` 是否被误删或移位。
2. **跨层契约一致性**：Python API/配置 Schema、Rust PyO3 导出与前端 TypeScript 表单字段/接口路径是否同步。
3. **资源与生命周期**：SQLite WAL 释放与 fork 安全、子进程/WebSocket/文件句柄清理、锁与 `asyncio` 事件循环不互相阻塞。
4. **工作区洁净度**：不得将调试脚本、临时日志、本地 Cookie/数据库文件或 gitignored 产物混入提交；不得顺手改动与任务无关的未追踪文件。