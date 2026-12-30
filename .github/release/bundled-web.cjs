const { registerPlugin } = require("release-please");
const { ManifestPlugin } = require("release-please/build/src/plugin");

class BundledWeb extends ManifestPlugin {
  async preconfigure(strategies, commits) {
    // The Mac app embeds the web UI. A commit touching both belongs in each changelog once.
    const included = new Set(commits.desktop.map((commit) => commit.sha));
    commits.desktop.push(...commits.app.filter((commit) => !included.has(commit.sha)));
    return strategies;
  }
}

registerPlugin("bundled-web", ({ github, targetBranch, repositoryConfig }) =>
  new BundledWeb(github, targetBranch, repositoryConfig),
);
