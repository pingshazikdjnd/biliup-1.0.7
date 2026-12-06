import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  collectChangelogVersions,
  compareSemver,
  findTopChangelogVersion,
  overrideReleaseVersion,
  parseReleasePrBodyVersion,
  parseVersionCommand,
  replaceReleasePrBodyVersion,
  replaceTopChangelogVersion,
  validateTargetVersion,
} from "./override-release-version.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const SYNC_SCRIPT = path.join(SCRIPT_DIR, "sync-version.mjs");

function git(cwd, args) {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

function writeFile(cwd, relPath, content) {
  const full = path.join(cwd, relPath);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, content, "utf8");
}

function createFixtureRepo() {
  const dir = mkdtempSync(path.join(os.tmpdir(), "biliup-ver-override-"));
  git(dir, ["init", "-b", "dev-1.0.7"]);
  git(dir, ["config", "user.name", "tester"]);
  git(dir, ["config", "user.email", "tester@example.com"]);

  // 基准分支 1.2.3
  writeFile(dir, "package.json", JSON.stringify({ name: "biliup", version: "1.2.3" }, null, 2) + "\n");
  writeFile(
    dir,
    "package-lock.json",
    JSON.stringify({ name: "biliup", version: "1.2.3", packages: { "": { name: "biliup", version: "1.2.3" } } }, null, 2) + "\n",
  );
  writeFile(dir, "crates/stream-gears/Cargo.toml", '[package]\nname = "stream-gears"\nversion = "1.2.3"\n');
  writeFile(dir, "tauri-app/src-tauri/Cargo.toml", '[package]\nname = "tauri-app"\nversion = "1.2.3"\n');
  writeFile(dir, "tauri-app/src-tauri/tauri.conf.json", JSON.stringify({ version: "1.2.3" }, null, 2) + "\n");
  writeFile(dir, "tauri-app/package.json", JSON.stringify({ name: "tauri-app", version: "1.2.3" }, null, 2) + "\n");
  writeFile(
    dir,
    "tauri-app/package-lock.json",
    JSON.stringify({ name: "tauri-app", version: "1.2.3", packages: { "": { version: "1.2.3" } } }, null, 2) + "\n",
  );
  writeFile(
    dir,
    "Cargo.lock",
    '[[package]]\nname = "stream-gears"\nversion = "1.2.3"\n\n[[package]]\nname = "tauri-app"\nversion = "1.2.3"\n',
  );
  writeFile(
    dir,
    "CHANGELOG.md",
    "# 更新日志\n\n## 标签含义\n\n- 🔧已修复的问题\n\n## 1.2.3\n\n### Patch Changes\n\n- fix: 旧修复 (#33)\n",
  );
  writeFile(
    dir,
    "docs/content/docs/guide/CHANGELOG.md",
    "+++\ntitle = \"更新日志\"\n+++\n\n## 标签含义\n- 🔧已修复的问题\n\n## 1.2.3\n\n### Patch Changes\n\n- fix: 旧修复 (#33)\n",
  );
  writeFile(
    dir,
    "app/changelog.generated.json",
    JSON.stringify(
      [{ version: "1.2.3", tag: "v1.2.3", date: "2026-12-05", items: [{ kind: "fix", title: "旧修复 (#33)" }] }],
      null,
      2,
    ) + "\n",
  );
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-m", "chore(release): v1.2.3"]);

  // 模拟 changesets 机器人创建的发版分支 1.2.4
  git(dir, ["checkout", "-b", "changeset-release/dev-1.0.7"]);
  writeFile(dir, "package.json", JSON.stringify({ name: "biliup", version: "1.2.4" }, null, 2) + "\n");
  writeFile(
    dir,
    "package-lock.json",
    JSON.stringify({ name: "biliup", version: "1.2.4", packages: { "": { name: "biliup", version: "1.2.4" } } }, null, 2) + "\n",
  );
  writeFile(
    dir,
    "CHANGELOG.md",
    "# 更新日志\n\n## 标签含义\n\n- 🔧已修复的问题\n\n## 1.2.4\n\n### Patch Changes\n\n- fix: 修复 WAL fork 问题 (#35)\n\n## 1.2.3\n\n### Patch Changes\n\n- fix: 旧修复 (#33)\n",
  );
  execFileSync(process.execPath, [SYNC_SCRIPT], { cwd: dir });
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-m", "chore(release): version packages"]);

  return dir;
}

test("parseVersionCommand handles valid and invalid comments", () => {
  assert.deepEqual(parseVersionCommand("/version 1.2.301"), {
    matched: true,
    version: "1.2.301",
    error: null,
  });
  assert.deepEqual(parseVersionCommand("  /version   v1.2.301 \n后续说明"), {
    matched: true,
    version: "1.2.301",
    error: null,
  });
  assert.equal(parseVersionCommand("/version").matched, true);
  assert.ok(parseVersionCommand("/version").error);
  assert.equal(parseVersionCommand("/version v").matched, true);
  assert.ok(parseVersionCommand("/version v").error);
  assert.equal(parseVersionCommand("/version vv1.2.301").matched, true);
  assert.ok(parseVersionCommand("/version vv1.2.301").error);
  assert.equal(parseVersionCommand("/version vV").matched, true);
  assert.ok(parseVersionCommand("/version vV").error);
  assert.equal(parseVersionCommand("/version 1.2.301 extra").matched, true);
  assert.ok(parseVersionCommand("/version 1.2.301 extra").error);
  assert.deepEqual(parseVersionCommand("/versioning 1.2.301"), {
    matched: false,
    version: null,
    error: null,
  });
  assert.deepEqual(parseVersionCommand("LGTM!"), {
    matched: false,
    version: null,
    error: null,
  });
});

test("parseReleasePrBodyVersion and replaceReleasePrBodyVersion handle release PR bodies safely", () => {
  const sampleBody = [
    "This PR was opened by the Changesets release action.",
    "",
    "```md",
    "## biliup@9.9.9",
    "```",
    "",
    "# Releases",
    "## biliup@1.2.4",
    "",
    "### Patch Changes",
    "",
    "- fix: 修复问题 (#35)",
    "",
    "## Summary by cubic",
    "Bumps all packages to version 1.2.4.",
  ].join("\n");

  assert.deepEqual(parseReleasePrBodyVersion(sampleBody), {
    found: true,
    version: "1.2.4",
    raw: "1.2.4",
    error: null,
  });

  // 支持可选的单个 v/V 前缀
  assert.deepEqual(
    parseReleasePrBodyVersion(sampleBody.replace("## biliup@1.2.4", "## biliup@v1.2.301")),
    {
      found: true,
      version: "1.2.301",
      raw: "v1.2.301",
      error: null,
    },
  );

  // 非法格式应明确报错（空版本、多余前缀、多余参数）
  const emptyVer = parseReleasePrBodyVersion("# Releases\n## biliup@\n");
  assert.equal(emptyVer.found, true);
  assert.ok(emptyVer.error);

  const bareV = parseReleasePrBodyVersion("# Releases\n## biliup@v\n");
  assert.equal(bareV.found, true);
  assert.ok(bareV.error);

  const doubleV = parseReleasePrBodyVersion("# Releases\n## biliup@vv1.2.301\n");
  assert.equal(doubleV.found, true);
  assert.ok(doubleV.error);

  const extraTokens = parseReleasePrBodyVersion("# Releases\n## biliup@1.2.301 extra\n");
  assert.equal(extraTokens.found, true);
  assert.ok(extraTokens.error);

  // 无 # Releases 段落、仅出现在 # Releases 之前、或仅在代码块内出现时应安全处理
  assert.deepEqual(parseReleasePrBodyVersion("```md\n## biliup@1.2.301\n```"), {
    found: false,
    version: null,
    raw: null,
    error: null,
  });
  assert.deepEqual(parseReleasePrBodyVersion("## biliup@1.2.301\n"), {
    found: false,
    version: null,
    raw: null,
    error: null,
  });
  assert.deepEqual(parseReleasePrBodyVersion(null), {
    found: false,
    version: null,
    raw: null,
    error: null,
  });

  // # Releases 之前出现同名标题或行内含反引号的伪围栏（如 ```js`）不应干扰真正的发布版本标题
  const bodyWithStrayAndInlineBackticks = [
    "## biliup@0.0.1",
    "",
    "```js` inline backtick should not open a code fence",
    "",
    "# Releases",
    "## biliup@1.2.4",
    "",
    "# Notes",
    "## biliup@8.8.8",
  ].join("\n");
  assert.deepEqual(parseReleasePrBodyVersion(bodyWithStrayAndInlineBackticks), {
    found: true,
    version: "1.2.4",
    raw: "1.2.4",
    error: null,
  });
  const replacedScoped = replaceReleasePrBodyVersion(bodyWithStrayAndInlineBackticks, "1.2.301");
  assert.equal(replacedScoped.found, true);
  assert.equal(replacedScoped.replaced, true);
  assert.ok(replacedScoped.content.includes("## biliup@0.0.1"));
  assert.ok(replacedScoped.content.includes("# Releases\n## biliup@1.2.301"));
  assert.ok(replacedScoped.content.includes("# Notes\n## biliup@8.8.8"));

  // 反向同步替换 PR 描述中的版本标题（保留代码块与其余内容）
  const replaced = replaceReleasePrBodyVersion(sampleBody, "1.2.301");
  assert.equal(replaced.found, true);
  assert.equal(replaced.replaced, true);
  assert.ok(replaced.content.includes("## biliup@1.2.301"));
  assert.ok(replaced.content.includes("```md\n## biliup@9.9.9\n```"));
  assert.ok(replaced.content.includes("## Summary by cubic"));
  assert.ok(!replaced.content.includes("## biliup@1.2.4"));

  // 已一致时返回 found: true, replaced: false；缺失时返回 found: false, replaced: false
  const noop = replaceReleasePrBodyVersion(replaced.content, "1.2.301");
  assert.equal(noop.found, true);
  assert.equal(noop.replaced, false);
  assert.equal(noop.content, replaced.content);

  const missing = replaceReleasePrBodyVersion("No releases heading here", "1.2.301");
  assert.equal(missing.found, false);
  assert.equal(missing.replaced, false);

  // 保留 CRLF 换行符
  const crlfBody = "# Releases\r\n## biliup@v1.2.301\r\n\r\n- fix: test\r\n";
  const crlfReplaced = replaceReleasePrBodyVersion(crlfBody, "1.2.301");
  assert.equal(crlfReplaced.found, true);
  assert.equal(crlfReplaced.replaced, true);
  assert.equal(crlfReplaced.content, "# Releases\r\n## biliup@1.2.301\r\n\r\n- fix: test\r\n");
});

test("validateTargetVersion enforces strict SemVer, monotonic upgrade, and MSI bounds", () => {
  assert.equal(compareSemver("1.2.301", "1.2.3"), 1);
  assert.equal(compareSemver("1.2.3", "1.2.3"), 0);
  assert.equal(compareSemver("1.2.2", "1.2.3"), -1);

  assert.equal(validateTargetVersion("1.2.301", { baseVersion: "1.2.3" }).ok, true);
  assert.equal(validateTargetVersion("1.3.0", { baseVersion: "1.2.3" }).ok, true);
  assert.equal(validateTargetVersion("1.2.3", { baseVersion: "1.2.3" }).ok, false);
  assert.equal(validateTargetVersion("1.2.2", { baseVersion: "1.2.3" }).ok, false);
  assert.equal(validateTargetVersion("1.1.99", { baseVersion: "1.2.3" }).ok, false);
  assert.equal(validateTargetVersion("1.2.4", { baseVersion: "" }).ok, false);
  assert.equal(validateTargetVersion("1.2.4", { baseVersion: "invalid" }).ok, false);
  assert.equal(validateTargetVersion("1.2.4", { baseVersion: "1.2.3-beta.1" }).ok, false);
  assert.equal(validateTargetVersion("1.2.03").ok, false);
  assert.equal(validateTargetVersion("1.2.3.1").ok, false);
  assert.equal(validateTargetVersion("1.2.3-beta.1").ok, false);
  assert.equal(validateTargetVersion("256.0.0").ok, false);
  assert.equal(validateTargetVersion("1.2.65536").ok, false);
});

test("findTopChangelogVersion and replaceTopChangelogVersion ignore non-version headings and code fences", () => {
  const md = [
    "# 更新日志",
    "",
    "## 标签含义",
    "",
    "```md",
    "## 9.9.9",
    "```",
    "",
    "## 1.2.4",
    "",
    "## 1.2.3",
  ].join("\n");
  assert.equal(findTopChangelogVersion(md), "1.2.4");
  const { content, replaced } = replaceTopChangelogVersion(md, "1.2.4", "1.2.301");
  assert.equal(replaced, true);
  assert.equal(findTopChangelogVersion(content), "1.2.301");
  assert.ok(content.includes("## 9.9.9"));
  assert.ok(content.includes("## 1.2.3"));
  assert.ok(!content.includes("## 1.2.4"));
});

test("overrideReleaseVersion syncs all files via --target-version and supports repeated overrides without stale entries", () => {
  const dir = createFixtureRepo();
  try {
    const res1 = overrideReleaseVersion({
      cwd: dir,
      targetVersion: "1.2.301",
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    assert.equal(res1.previousVersion, "1.2.4");
    assert.equal(res1.version, "1.2.301");
    assert.equal(res1.changed, true);
    assert.ok(res1.changedFiles.includes("package.json"));
    assert.ok(res1.changedFiles.includes("CHANGELOG.md"));
    assert.ok(res1.changedFiles.includes("crates/stream-gears/Cargo.toml"));
    assert.ok(res1.changedFiles.includes("app/changelog.generated.json"));

    assert.equal(JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8")).version, "1.2.301");
    const rootLock = JSON.parse(readFileSync(path.join(dir, "package-lock.json"), "utf8"));
    assert.equal(rootLock.version, "1.2.301");
    assert.equal(rootLock.packages[""].version, "1.2.301");

    const tauriPkg = JSON.parse(readFileSync(path.join(dir, "tauri-app/package.json"), "utf8"));
    assert.equal(tauriPkg.version, "1.2.301");
    const tauriLock = JSON.parse(readFileSync(path.join(dir, "tauri-app/package-lock.json"), "utf8"));
    assert.equal(tauriLock.version, "1.2.301");
    assert.equal(tauriLock.packages[""].version, "1.2.301");
    assert.equal(
      JSON.parse(readFileSync(path.join(dir, "tauri-app/src-tauri/tauri.conf.json"), "utf8")).version,
      "1.2.301",
    );

    assert.ok(readFileSync(path.join(dir, "crates/stream-gears/Cargo.toml"), "utf8").includes('version = "1.2.301"'));
    assert.ok(readFileSync(path.join(dir, "tauri-app/src-tauri/Cargo.toml"), "utf8").includes('version = "1.2.301"'));
    const cargoLock = readFileSync(path.join(dir, "Cargo.lock"), "utf8");
    assert.match(cargoLock, /\[\[package\]\]\r?\nname = "stream-gears"\r?\nversion = "1\.2\.301"/);
    assert.match(cargoLock, /\[\[package\]\]\r?\nname = "tauri-app"\r?\nversion = "1\.2\.301"/);

    const docsCl = readFileSync(path.join(dir, "docs/content/docs/guide/CHANGELOG.md"), "utf8");
    assert.ok(docsCl.includes("## 1.2.301"));
    assert.ok(!docsCl.includes("## 1.2.4"));

    const webCl = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.deepEqual(webCl.map((e) => e.version), ["1.2.301", "1.2.3"]);

    // 模拟跨午夜后（日期变化）且维护者手工调整了 item.kind，对同一版本重复执行应保留原 date 与 kind 且为真正 no-op
    webCl[0].date = "2020-01-01";
    webCl[0].items[0].kind = "warn";
    writeFile(dir, "app/changelog.generated.json", JSON.stringify(webCl, null, 2) + "\n");
    git(dir, ["add", "-A"]);
    git(dir, ["commit", "-m", "chore(release): sync 1.2.301 with custom kind"]);
    // 未跟踪的无关文件不应影响 changedFiles 判定
    writeFile(dir, "untracked_noise.tmp", "ignore me\n");
    const resNoop = overrideReleaseVersion({
      cwd: dir,
      targetVersion: "1.2.301",
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    assert.equal(resNoop.changed, false);
    assert.deepEqual(resNoop.changedFiles, []);
    rmSync(path.join(dir, "untracked_noise.tmp"), { force: true });
    const webClAfterNoop = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.equal(webClAfterNoop[0].date, "2020-01-01");
    assert.equal(webClAfterNoop[0].items[0].kind, "warn");

    // 模拟用户在 PR 中直接手动编辑 package.json 为 1.2.302，不传 targetVersion 自动同步且继续保留手工 kind
    writeFile(dir, "package.json", JSON.stringify({ name: "biliup", version: "1.2.302" }, null, 2) + "\n");
    git(dir, ["add", "package.json"]);
    git(dir, ["commit", "-m", "chore: edit package.json to 1.2.302"]);

    const res2 = overrideReleaseVersion({
      cwd: dir,
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    assert.equal(res2.previousVersion, "1.2.301");
    assert.equal(res2.version, "1.2.302");
    assert.equal(res2.changed, true);

    const webCl2 = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.deepEqual(webCl2.map((e) => e.version), ["1.2.302", "1.2.3"]);
    assert.equal(webCl2[0].items[0].kind, "warn");
    assert.ok(!readFileSync(path.join(dir, "docs/content/docs/guide/CHANGELOG.md"), "utf8").includes("## 1.2.301"));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("overrideReleaseVersion preserves manual kind overrides while refreshing auto-classified kind changes", () => {
  const dir = createFixtureRepo();
  try {
    // 准备包含两条 fix 记录的 1.2.4 发版提交
    writeFile(
      dir,
      "CHANGELOG.md",
      [
        "# 更新日志",
        "",
        "## 标签含义",
        "",
        "- 🔧已修复的问题",
        "",
        "## 1.2.4",
        "",
        "### Patch Changes",
        "",
        "- fix: 手工改为 warn 的条目",
        "- fix: 优化上传",
        "",
        "## 1.2.3",
        "",
        "### Patch Changes",
        "",
        "- fix: 旧修复 (#33)",
        "",
      ].join("\n"),
    );
    overrideReleaseVersion({
      cwd: dir,
      targetVersion: "1.2.4",
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    git(dir, ["add", "-A"]);
    git(dir, ["commit", "-m", "chore(release): prepare two fix items"]);

    // 1. 维护者仅手工把第一条从 fix 改为 warn，第二条保持自动生成的 fix
    const webCl = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.deepEqual(
      webCl[0].items.map((item) => ({ title: item.title, kind: item.kind })),
      [
        { title: "手工改为 warn 的条目", kind: "fix" },
        { title: "优化上传", kind: "fix" },
      ],
    );
    webCl[0].items[0].kind = "warn";
    writeFile(dir, "app/changelog.generated.json", JSON.stringify(webCl, null, 2) + "\n");
    git(dir, ["add", "app/changelog.generated.json"]);
    git(dir, ["commit", "-m", "chore: manually override first item kind to warn"]);

    // 2. 维护者在 CHANGELOG.md 中将第二条从 fix: 优化上传 改为 feat: 优化上传（标题不变，不改 generated.json）
    const nextChangelog = readFileSync(path.join(dir, "CHANGELOG.md"), "utf8").replace(
      "- fix: 优化上传",
      "- feat: 优化上传",
    );
    writeFile(dir, "CHANGELOG.md", nextChangelog);
    git(dir, ["add", "CHANGELOG.md"]);
    git(dir, ["commit", "-m", "docs: reclassify upload optimization as feat"]);

    // 3. 重新同步同版本：手工 warn 保留，非手工旧 fix 必须刷新为 feat
    const resSame = overrideReleaseVersion({
      cwd: dir,
      targetVersion: "1.2.4",
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    assert.equal(resSame.changed, true);
    assert.ok(resSame.changedFiles.includes("app/changelog.generated.json"));
    const webAfterSame = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.deepEqual(
      webAfterSame[0].items.map((item) => ({ title: item.title, kind: item.kind })),
      [
        { title: "手工改为 warn 的条目", kind: "warn" },
        { title: "优化上传", kind: "feat" },
      ],
    );

    // 4. 提交同步结果后再改版到 1.2.301，手工 warn 与刷新后的 feat 均保持正确
    git(dir, ["add", "-A"]);
    git(dir, ["commit", "-m", "chore(release): sync refreshed kinds"]);
    const resOverride = overrideReleaseVersion({
      cwd: dir,
      targetVersion: "1.2.301",
      baseRef: "dev-1.0.7",
      skipRemoteTagCheck: true,
      syncScriptPath: SYNC_SCRIPT,
    });
    assert.equal(resOverride.version, "1.2.301");
    const webAfterOverride = JSON.parse(readFileSync(path.join(dir, "app/changelog.generated.json"), "utf8"));
    assert.deepEqual(
      webAfterOverride[0].items.map((item) => ({ title: item.title, kind: item.kind })),
      [
        { title: "手工改为 warn 的条目", kind: "warn" },
        { title: "优化上传", kind: "feat" },
      ],
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("overrideReleaseVersion rejects reverting, downgrading, or reusing historical changelog versions", () => {
  const dir = createFixtureRepo();
  try {
    assert.throws(
      () =>
        overrideReleaseVersion({
          cwd: dir,
          targetVersion: "1.2.3",
          baseRef: "dev-1.0.7",
          skipRemoteTagCheck: true,
          syncScriptPath: SYNC_SCRIPT,
        }),
      /与基准分支当前版本相同/,
    );
    assert.throws(
      () =>
        overrideReleaseVersion({
          cwd: dir,
          targetVersion: "1.2.2",
          baseRef: "dev-1.0.7",
          skipRemoteTagCheck: true,
          syncScriptPath: SYNC_SCRIPT,
        }),
      /低于基准分支当前版本/,
    );

    // 基准分支历史 CHANGELOG 中已存在 1.2.9 时应拒绝复用
    git(dir, ["checkout", "dev-1.0.7"]);
    const baseCl = readFileSync(path.join(dir, "CHANGELOG.md"), "utf8");
    writeFile(dir, "CHANGELOG.md", `${baseCl}\n## 1.2.9\n\n- fix: historical\n`);
    git(dir, ["add", "CHANGELOG.md"]);
    git(dir, ["commit", "-m", "docs: historical entry"]);
    assert.ok(collectChangelogVersions(readFileSync(path.join(dir, "CHANGELOG.md"), "utf8")).has("1.2.9"));

    git(dir, ["checkout", "changeset-release/dev-1.0.7"]);
    assert.throws(
      () =>
        overrideReleaseVersion({
          cwd: dir,
          targetVersion: "1.2.9",
          baseRef: "dev-1.0.7",
          skipRemoteTagCheck: true,
          syncScriptPath: SYNC_SCRIPT,
        }),
      /已存在于历史 CHANGELOG\.md 记录中/,
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
