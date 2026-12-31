const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const test = require("node:test");
const { Manifest } = require("release-please");
const config = require("../../release-please-config.json");
require("./bundled-web.cjs");
require("./scoped-python.cjs");

const versions = {
  ...require("../../.release-please-manifest.json"),
  ".": "0.1.0",
  app: "0.1.0",
  desktop: "0.1.0-beta.4",
};
const web = "app/src/ui.ts";
const app = "desktop/host.py";
const base = "a".repeat(40);
const nextApp = { "octomate-app": "0.1.0-beta.5" };

for (const [name, files, footer, expected, previous = versions] of [
  [
    "first app beta",
    [app],
    "",
    { "octomate-app": "0.1.0-beta.1" },
    { ...versions, desktop: "0.0.0" },
  ],
  ["app only", [app], "", nextApp],
  ["core only", ["octomate/server.py"], "", { octomate: "0.1.1", ...nextApp }],
  [
    "core and web",
    ["octomate/server.py", web],
    "",
    { octomate: "0.1.1", "octomate-web": "0.1.1", ...nextApp },
  ],
  ["web only", [web], "", { "octomate-web": "0.1.1", ...nextApp }],
  ["shared", [web, app], "", { "octomate-web": "0.1.1", ...nextApp }],
  [
    "web version override",
    [web],
    "\n\nRelease-As: 0.3.0",
    { "octomate-web": "0.3.0", ...nextApp },
  ],
]) {
  test(name, async () => {
    const github = {
      repository: { owner: "test", repo: "octomate" },
      async findFilesByFilenameAndRef() {
        return [];
      },
      async getFileJson(file) {
        return file === "release-please-config.json" ? config : previous;
      },
      async getFileContentsOnBranch(file) {
        return { parsedContent: readFileSync(file, "utf8") };
      },
      async *releaseIterator() {
        for (const [path, version] of Object.entries(previous)) {
          if (version === "0.0.0") continue;
          const tagName = `${config.packages[path].component}-v${version}`;
          yield { sha: base, tagName };
        }
      },
      async *tagIterator() {},
      async *mergeCommitIterator() {
        yield { sha: "b".repeat(40), files, message: "fix: sample change" + footer };
        yield { sha: base, files: [], message: "chore: release main" };
      },
    };
    const manifest = await Manifest.fromManifest(github, "main");
    const [pr] = await manifest.buildPullRequests();
    const actual = {};
    for (const { component, version, notes } of pr.body.releaseData) {
      actual[component] = version.toString();
      assert.equal(notes.match(/sample change/g)?.length, 1);
    }
    assert.deepEqual(actual, expected);
    github.pullRequestIterator = async function* () {
      yield {
        number: 1,
        sha: "c".repeat(40),
        labels: pr.labels,
        headBranchName: pr.headRefName,
        title: pr.title.toString(),
        body: pr.body.toString(),
      };
    };
    const releases = await manifest.buildReleases();
    assert.equal(releases.length, Object.keys(expected).length);
    for (const { path, tag, prerelease } of releases) {
      const component = config.packages[path].component;
      assert.equal(tag.toString(), `${component}-v${expected[component]}`);
      assert.equal(Boolean(prerelease), path === "desktop");
    }
  });
}
