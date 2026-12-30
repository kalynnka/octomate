const { registerPlugin } = require("release-please");
const { ManifestPlugin } = require("release-please/build/src/plugin");

const versionFooter = /^release-as:.*$/gim;

class BundledWeb extends ManifestPlugin {
  async preconfigure(strategies, commits) {
    const included = new Set(commits.desktop.map((commit) => commit.sha));
    for (const commit of commits.app) {
      if (included.has(commit.sha)) continue;
      // The app embeds web changes, but a web-only Release-As belongs to the web version.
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
