const { registerPlugin } = require("release-please");
const { ManifestPlugin } = require("release-please/build/src/plugin");

const versionFooter = /^release-as:.*$/gim;

class BundledWeb extends ManifestPlugin {
  async preconfigure(strategies, commits) {
    const included = new Set(commits.desktop.map((commit) => commit.sha));
    const core = commits["."].filter((commit) =>
      commit.files?.some((file) => /^(octomate\/|tentacles\/|pyproject\.toml$|uv\.lock$)/.test(file)),
    );
    for (const commit of [...commits.app, ...core]) {
      if (included.has(commit.sha)) continue;
      included.add(commit.sha);
      // Each bundled component keeps its own Release-As override.
      const { message, pullRequest } = commit;
      commits.desktop.push({
        ...commit,
        message: message.replace(versionFooter, ""),
        pullRequest: pullRequest && {
          ...pullRequest,
          body: pullRequest.body.replace(versionFooter, ""),
        },
      });
    }
    return strategies;
  }
}

registerPlugin("bundled-web", ({ github, targetBranch, repositoryConfig }) =>
  new BundledWeb(github, targetBranch, repositoryConfig),
);
