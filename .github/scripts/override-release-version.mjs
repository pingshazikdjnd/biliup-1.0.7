import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { extractSection, parseChangelogSection } from "./sync-version.mjs";

const STRICT_SEMVER_RE = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const VERSION_HEADING_RE = /^## (\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\s*$/;
const MSI_MAX_MAJOR_MINOR = 255;
const MSI_MAX_PATCH = 65535;
const DEFAULT_RELEASE_PACKAGE_NAME = "biliup";

function escapeRegExp(str) {
  return String(str).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
export const MANAGED_FILES = [
  "package.json",
  "package-lock.json",
  "CHANGELOG.md",
  "crates/stream-gears/Cargo.toml",
  "tauri-app/src-tauri/Cargo.toml",
  "tauri-app/src-tauri/tauri.conf.json",
  "tauri-app/package.json",
  "tauri-app/package-lock.json",
  "Cargo.lock",
  "docs/content/docs/guide/CHANGELOG.md",
  "app/changelog.generated.json",
];

export function parseVersionCommand(commentBody) {
  if (typeof commentBody !== "string") {
    return { matched: false, version: null, error: null };
  }
  const firstLine = commentBody
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .find(Boolean);
  if (!firstLine) {
    return { matched: false, version: null, error: null };
  }
  if (!/^\/version(?:\s|$)/i.test(firstLine)) {
    return { matched: false, version: null, error: null };
  }
  const rest = firstLine.replace(/^\/version/i, "").trim();
  if (!rest) {
    return {
      matched: true,
      version: null,
      error: "缺少版本号参数，用法：`/version 1.2.301`",
    };
  }
  const parts = rest.split(/\s+/);
  if (parts.length !== 1) {
    return {
      matched: true,
      version: null,
      error: `版本号参数格式无效（收到多余参数），用法：\`/version 1.2.301\``,
    };
  }
  const rawVersion = parts[0].replace(/^[vV]/, "");
  if (!rawVersion) {
    return {
      matched: true,
      version: null,
      error: "缺少版本号参数，用法：`/version 1.2.301`",
    };
  }
  if (/^[vV]/.test(rawVersion)) {
    return {
      matched: true,
      version: null,
      error: `版本号参数 \`${parts[0]}\` 包含多余前缀，用法：\`/version 1.2.301\``,
    };
  }
  return { matched: true, version: rawVersion, error: null };
}

export function parseReleasePrBodyVersion(
  prBody,
  { packageName = DEFAULT_RELEASE_PACKAGE_NAME } = {},
) {
  if (typeof prBody !== "string") {
    return { found: false, version: null, raw: null, error: null };
  }
  const headingRe = new RegExp(`^##\\s+${escapeRegExp(packageName)}@(.*)$`);
  const lines = prBody.replace(/\r\n/g, "\n").split("\n");
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fenceChar) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fenceChar &&
        fenceMatch[1].length >= fenceLen &&
        fenceMatch[2].trim() === ""
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      continue;
    }
    const m = line.match(headingRe);
    if (!m) continue;

    const raw = m[1].trim();
    if (!raw) {
      return {
        found: true,
        version: null,
        raw: "",
        error: `PR 描述中的 \`## ${packageName}@\` 缺少版本号，示例：\`## ${packageName}@1.2.301\``,
      };
    }
    if (/\s/.test(raw)) {
      return {
        found: true,
        version: null,
        raw,
        error: `PR 描述中的 \`## ${packageName}@${raw}\` 包含多余内容，示例：\`## ${packageName}@1.2.301\``,
      };
    }
    const stripped = raw.replace(/^[vV]/, "");
    if (!stripped) {
      return {
        found: true,
        version: null,
        raw,
        error: `PR 描述中的 \`## ${packageName}@${raw}\` 缺少版本号，示例：\`## ${packageName}@1.2.301\``,
      };
    }
    if (/^[vV]/.test(stripped)) {
      return {
        found: true,
        version: null,
        raw,
        error: `PR 描述中的 \`## ${packageName}@${raw}\` 包含多余前缀，示例：\`## ${packageName}@1.2.301\``,
      };
    }
    return { found: true, version: stripped, raw, error: null };
  }

  return { found: false, version: null, raw: null, error: null };
}

export function replaceReleasePrBodyVersion(
  prBody,
  newVersion,
  { packageName = DEFAULT_RELEASE_PACKAGE_NAME } = {},
) {
  if (typeof prBody !== "string") {
    return { content: prBody, replaced: false };
  }
  const headingRe = new RegExp(`^##\\s+${escapeRegExp(packageName)}@(.*)$`);
  const eol = prBody.includes("\r\n") ? "\r\n" : "\n";
  const lines = prBody.replace(/\r\n/g, "\n").split("\n");
  let fenceChar = "";
  let fenceLen = 0;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fenceChar) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fenceChar &&
        fenceMatch[1].length >= fenceLen &&
        fenceMatch[2].trim() === ""
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      continue;
    }
    if (!headingRe.test(line)) continue;

    const desired = `## ${packageName}@${newVersion}`;
    if (line === desired) {
      return { content: prBody, replaced: false };
    }
    lines[i] = desired;
    return { content: lines.join(eol), replaced: true };
  }

  return { content: prBody, replaced: false };
}

export function compareSemver(a, b) {
  const ma = String(a ?? "").trim().match(STRICT_SEMVER_RE);
  const mb = String(b ?? "").trim().match(STRICT_SEMVER_RE);
  if (!ma || !mb) return null;
  for (let i = 1; i <= 3; i++) {
    const diff = Number(ma[i]) - Number(mb[i]);
    if (diff !== 0) return diff > 0 ? 1 : -1;
  }
  return 0;
}

export function validateTargetVersion(rawVersion, { baseVersion = undefined } = {}) {
  if (typeof rawVersion !== "string" || !rawVersion.trim()) {
    return { ok: false, version: null, error: "版本号不能为空。" };
  }
  const version = rawVersion.trim();
  const match = version.match(STRICT_SEMVER_RE);
  if (!match) {
    return {
      ok: false,
      version: null,
      error: `版本号 \`${version}\` 不符合三段式纯数字 SemVer 格式（例如 \`1.2.301\`，不允许前导零或后缀）。`,
    };
  }
  const major = Number(match[1]);
  const minor = Number(match[2]);
  const patch = Number(match[3]);
  if (
    major > MSI_MAX_MAJOR_MINOR ||
    minor > MSI_MAX_MAJOR_MINOR ||
    patch > MSI_MAX_PATCH
  ) {
    return {
      ok: false,
      version: null,
      error: `版本号 \`${version}\` 超出 Windows MSI 限制（major/minor <= ${MSI_MAX_MAJOR_MINOR}，patch <= ${MSI_MAX_PATCH}）。`,
    };
  }
  if (baseVersion !== undefined && baseVersion !== null) {
    if (typeof baseVersion !== "string" || !baseVersion.trim()) {
      return {
        ok: false,
        version: null,
        error: "基准分支版本号为空或缺失，无法执行版本递增校验。",
      };
    }
    const normalizedBase = baseVersion.trim();
    const cmp = compareSemver(version, normalizedBase);
    if (cmp === null) {
      return {
        ok: false,
        version: null,
        error: `基准分支版本号 \`${normalizedBase}\` 不是合法的三段式 SemVer，无法执行版本递增校验。`,
      };
    }
    if (cmp === 0) {
      return {
        ok: false,
        version: null,
        error: `目标版本号 \`${version}\` 与基准分支当前版本相同；如需覆盖已发布版本，请先删除旧 Release 与 tag 后手动触发 Release workflow。`,
      };
    }
    if (cmp < 0) {
      return {
        ok: false,
        version: null,
        error: `目标版本号 \`${version}\` 低于基准分支当前版本 \`${normalizedBase}\`，不允许降级发版（Windows MSI 也会拒绝降级安装）。`,
      };
    }
  }
  return { ok: true, version, error: null };
}

export function collectChangelogVersions(markdown) {
  const versions = new Set();
  if (typeof markdown !== "string") return versions;
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fenceChar) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fenceChar &&
        fenceMatch[1].length >= fenceLen &&
        fenceMatch[2].trim() === ""
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      continue;
    }
    const m = line.match(VERSION_HEADING_RE);
    if (m) {
      versions.add(m[1]);
    }
  }
  return versions;
}

export function findTopChangelogVersion(markdown) {
  if (typeof markdown !== "string") return null;
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fenceChar) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fenceChar &&
        fenceMatch[1].length >= fenceLen &&
        fenceMatch[2].trim() === ""
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      continue;
    }
    const m = line.match(VERSION_HEADING_RE);
    if (m) {
      return m[1];
    }
  }
  return null;
}

export function replaceTopChangelogVersion(markdown, oldVersion, newVersion) {
  if (oldVersion === newVersion) {
    return { content: markdown, replaced: false };
  }
  const eol = markdown.includes("\r\n") ? "\r\n" : "\n";
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  let fenceChar = "";
  let fenceLen = 0;
  let replaced = false;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fenceChar) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fenceChar &&
        fenceMatch[1].length >= fenceLen &&
        fenceMatch[2].trim() === ""
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      continue;
    }
    const m = line.match(VERSION_HEADING_RE);
    if (m) {
      if (m[1] !== oldVersion) {
        throw new Error(
          `CHANGELOG.md 顶部版本号为 ${m[1]}，与预期 ${oldVersion} 不一致`,
        );
      }
      lines[i] = `## ${newVersion}`;
      replaced = true;
      break;
    }
  }

  if (!replaced) {
    throw new Error(`未在 CHANGELOG.md 中找到顶部版本标题 ## ${oldVersion}`);
  }
  return { content: lines.join(eol), replaced: true };
}

function writePreservingEol(filePath, transform) {
  const raw = readFileSync(filePath, "utf8");
  const eol = raw.includes("\r\n") ? "\r\n" : "\n";
  const normalized = raw.replace(/\r\n/g, "\n");
  let next = transform(normalized);
  if (eol === "\r\n") {
    next = next.replace(/\n/g, "\r\n");
  }
  if (next !== raw) {
    writeFileSync(filePath, next, "utf8");
    return true;
  }
  return false;
}

function updateJsonVersion(filePath, version) {
  return writePreservingEol(filePath, (norm) => {
    const data = JSON.parse(norm);
    data.version = version;
    return `${JSON.stringify(data, null, 2)}\n`;
  });
}

function updateNpmLockVersion(filePath, version) {
  if (!existsSync(filePath)) return false;
  return writePreservingEol(filePath, (norm) => {
    const lock = JSON.parse(norm);
    lock.version = version;
    if (lock.packages && lock.packages[""]) {
      lock.packages[""].version = version;
    }
    return `${JSON.stringify(lock, null, 2)}\n`;
  });
}

function gitShowFile(baseRef, relPath, cwd) {
  const res = spawnSync("git", ["show", `${baseRef}:${relPath}`], {
    cwd,
    encoding: "utf8",
  });
  if (res.status !== 0) {
    const err = (res.stderr || res.stdout || "").trim();
    throw new Error(`无法读取基准分支文件 ${baseRef}:${relPath}: ${err}`);
  }
  return res.stdout;
}

function readPairedChangelogForWebEntries(cwd, headChangelog) {
  const dirtyRes = spawnSync(
    "git",
    ["status", "--porcelain", "--", "app/changelog.generated.json"],
    { cwd, encoding: "utf8" },
  );
  if (dirtyRes.status === 0 && dirtyRes.stdout.trim().length > 0) {
    return headChangelog;
  }
  const logRes = spawnSync(
    "git",
    ["log", "-n", "1", "--format=%H", "--", "app/changelog.generated.json"],
    { cwd, encoding: "utf8" },
  );
  const lastWebCommit = logRes.status === 0 ? logRes.stdout.trim() : "";
  if (!lastWebCommit) {
    return headChangelog;
  }
  try {
    return gitShowFile(lastWebCommit, "CHANGELOG.md", cwd);
  } catch {
    return headChangelog;
  }
}

function checkRemoteTagExists(tag, cwd) {
  const res = spawnSync(
    "git",
    ["ls-remote", "--exit-code", "--tags", "origin", `refs/tags/${tag}`],
    { cwd, encoding: "utf8" },
  );
  if (res.status === 0) return true;
  if (res.status === 2) return false;
  const detail = (res.stderr || res.stdout || "").trim();
  throw new Error(
    `校验远端 tag ${tag} 失败 (exit ${res.status})${detail ? `: ${detail}` : ""}`,
  );
}

function parseCliArgs(argv) {
  let targetVersion = null;
  let baseRef = "origin/dev-1.0.7";
  let skipRemoteTagCheck = false;
  let githubOutput = process.env.GITHUB_OUTPUT || null;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--target-version") {
      if (i + 1 >= argv.length) {
        throw new Error("Missing value for --target-version");
      }
      targetVersion = argv[++i].replace(/^[vV]/, "").trim();
    } else if (arg === "--base-ref") {
      if (i + 1 >= argv.length) {
        throw new Error("Missing value for --base-ref");
      }
      baseRef = argv[++i].trim();
    } else if (arg === "--skip-remote-tag-check") {
      skipRemoteTagCheck = true;
    } else if (arg === "--github-output") {
      if (i + 1 >= argv.length) {
        throw new Error("Missing value for --github-output");
      }
      githubOutput = argv[++i];
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  return { targetVersion, baseRef, skipRemoteTagCheck, githubOutput };
}

function writeOutputs(githubOutput, outputs) {
  if (!githubOutput) return;
  const lines = Object.entries(outputs).map(([k, v]) => {
    const safe = String(v ?? "").replace(/[\r\n]+/g, " ");
    return `${k}=${safe}`;
  });
  writeFileSync(githubOutput, `${lines.join("\n")}\n`, { flag: "a" });
}

export function overrideReleaseVersion({
  cwd = process.cwd(),
  targetVersion = null,
  baseRef = "origin/dev-1.0.7",
  skipRemoteTagCheck = false,
  syncScriptPath = null,
} = {}) {
  const pkgPath = path.join(cwd, "package.json");
  const rootPkg = JSON.parse(readFileSync(pkgPath, "utf8"));
  const currentPkgVersion =
    typeof rootPkg.version === "string" ? rootPkg.version.trim() : "";

  const basePkg = JSON.parse(gitShowFile(baseRef, "package.json", cwd));
  const baseVersion =
    typeof basePkg.version === "string" ? basePkg.version.trim() : "";

  const rawTarget = targetVersion ?? currentPkgVersion;
  const validation = validateTargetVersion(rawTarget, { baseVersion });
  if (!validation.ok) {
    throw new Error(validation.error);
  }
  const finalVersion = validation.version;

  const tag = `v${finalVersion}`;
  if (!skipRemoteTagCheck && checkRemoteTagExists(tag, cwd)) {
    throw new Error(
      `远端仓库已存在 tag \`${tag}\`，无法重复使用该版本号；请换一个未发布的新版本号。`,
    );
  }

  const changelogPath = path.join(cwd, "CHANGELOG.md");
  const headChangelog = readFileSync(changelogPath, "utf8");
  const baseChangelog = gitShowFile(baseRef, "CHANGELOG.md", cwd);
  const headTopVersion = findTopChangelogVersion(headChangelog);
  const baseTopVersion = findTopChangelogVersion(baseChangelog);
  const baseHistoricalVersions = collectChangelogVersions(baseChangelog);

  if (baseHistoricalVersions.has(finalVersion)) {
    throw new Error(
      `目标版本号 \`${finalVersion}\` 已存在于历史 CHANGELOG.md 记录中，不能复用历史版本号。`,
    );
  }

  if (!headTopVersion || headTopVersion === baseTopVersion) {
    throw new Error(
      `当前 PR 未在 CHANGELOG.md 顶部新增版本段落（当前顶部为 ${headTopVersion ?? "空"}，基准分支为 ${baseTopVersion ?? "空"}），无法同步版本号。`,
    );
  }

  const previousVersion = headTopVersion;

  // 仅保留维护者手工修改过的 WebUI item.kind（对比 app/changelog.generated.json 最后写入时对应的 CHANGELOG 自动分类）；
  // 同版本重跑时同时保留原 date
  const webChangelogPath = path.join(cwd, "app/changelog.generated.json");
  let preservedWebDate = null;
  const preservedKindsByTitle = new Map();
  if (existsSync(webChangelogPath)) {
    try {
      const currentWebEntries = JSON.parse(readFileSync(webChangelogPath, "utf8"));
      if (Array.isArray(currentWebEntries)) {
        const matched = currentWebEntries.find(
          (entry) => entry && entry.version === previousVersion,
        );
        if (matched) {
          if (previousVersion === finalVersion && typeof matched.date === "string") {
            preservedWebDate = matched.date;
          }
          if (Array.isArray(matched.items)) {
            const pairedChangelog = readPairedChangelogForWebEntries(cwd, headChangelog);
            const pairedTopVersion = findTopChangelogVersion(pairedChangelog);
            const pairedSection =
              extractSection(pairedChangelog, previousVersion) ||
              (pairedTopVersion ? extractSection(pairedChangelog, pairedTopVersion) : "");
            const autoKindsByTitle = new Map();
            for (const autoItem of parseChangelogSection(pairedSection).items) {
              if (autoItem && typeof autoItem.title === "string" && autoItem.kind) {
                autoKindsByTitle.set(autoItem.title, autoItem.kind);
              }
            }
            for (const item of matched.items) {
              if (item && typeof item.title === "string" && typeof item.kind === "string" && item.kind) {
                if (autoKindsByTitle.get(item.title) !== item.kind) {
                  preservedKindsByTitle.set(item.title, item.kind);
                }
              }
            }
          }
        }
      }
    } catch {
      // 忽略损坏的旧 JSON，交由后续基准恢复与 sync-version 重建
    }
  }

  if (headTopVersion !== finalVersion) {
    const { content } = replaceTopChangelogVersion(
      headChangelog,
      headTopVersion,
      finalVersion,
    );
    writeFileSync(changelogPath, content, "utf8");
  }

  // 先将派生更新日志恢复到基准分支状态，确保改版后不会残留旧版本号（如 1.2.4）的条目
  for (const relPath of [
    "docs/content/docs/guide/CHANGELOG.md",
    "app/changelog.generated.json",
  ]) {
    const fullPath = path.join(cwd, relPath);
    const baseContent = gitShowFile(baseRef, relPath, cwd);
    mkdirSync(path.dirname(fullPath), { recursive: true });
    writeFileSync(fullPath, baseContent, "utf8");
  }

  updateJsonVersion(pkgPath, finalVersion);
  updateNpmLockVersion(path.join(cwd, "package-lock.json"), finalVersion);

  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const resolvedSyncScript =
    syncScriptPath || path.join(scriptDir, "sync-version.mjs");
  const syncRes = spawnSync(process.execPath, [resolvedSyncScript], {
    cwd,
    encoding: "utf8",
  });
  if (syncRes.stdout) process.stdout.write(syncRes.stdout);
  if (syncRes.stderr) process.stderr.write(syncRes.stderr);
  if (syncRes.error || syncRes.status !== 0) {
    const stderrLines = (syncRes.stderr || "")
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
    const rootErr =
      (syncRes.error ? syncRes.error.message : null) ||
      stderrLines.find((l) => /^[A-Za-z]*Error:/.test(l)) ||
      (syncRes.signal ? `terminated by signal ${syncRes.signal}` : null) ||
      stderrLines[0] ||
      `exit code ${syncRes.status}`;
    throw new Error(`sync-version.mjs 执行失败: ${rootErr}`);
  }

  if ((preservedWebDate || preservedKindsByTitle.size > 0) && existsSync(webChangelogPath)) {
    writePreservingEol(webChangelogPath, (norm) => {
      const entries = JSON.parse(norm);
      if (Array.isArray(entries)) {
        const matched = entries.find((entry) => entry && entry.version === finalVersion);
        if (matched) {
          if (preservedWebDate && matched.date !== preservedWebDate) {
            matched.date = preservedWebDate;
          }
          if (preservedKindsByTitle.size > 0 && Array.isArray(matched.items)) {
            for (const item of matched.items) {
              if (item && typeof item.title === "string" && preservedKindsByTitle.has(item.title)) {
                item.kind = preservedKindsByTitle.get(item.title);
              }
            }
          }
        }
      }
      return `${JSON.stringify(entries, null, 2)}\n`;
    });
  }

  const statusRes = spawnSync(
    "git",
    ["status", "--porcelain", "--", ...MANAGED_FILES],
    {
      cwd,
      encoding: "utf8",
    },
  );
  if (statusRes.status !== 0) {
    throw new Error(`git status 失败: ${(statusRes.stderr || "").trim()}`);
  }
  const changedFiles = statusRes.stdout
    .split(/\r?\n/)
    .filter((line) => line.length >= 4)
    .map((line) => line.slice(3).trim())
    .filter(Boolean);

  return {
    previousVersion,
    version: finalVersion,
    changed: changedFiles.length > 0,
    changedFiles,
  };
}

function main() {
  const { targetVersion, baseRef, skipRemoteTagCheck, githubOutput } =
    parseCliArgs(process.argv.slice(2));
  const result = overrideReleaseVersion({
    cwd: process.cwd(),
    targetVersion,
    baseRef,
    skipRemoteTagCheck,
  });
  writeOutputs(githubOutput, {
    previous_version: result.previousVersion,
    version: result.version,
    changed: result.changed ? "true" : "false",
    changed_files: result.changedFiles.join(", "),
  });
  console.log(
    `[override-release-version] ${result.previousVersion} -> ${result.version} (changed=${result.changed})`,
  );
}

const isEntry =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isEntry) {
  try {
    main();
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    console.error(`::error::${message}`);
    process.exit(1);
  }
}
