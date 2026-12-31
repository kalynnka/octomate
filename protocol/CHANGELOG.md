# Changelog

## [0.0.6](https://github.com/kalynnka/octomate/compare/octomate-protocol-v0.0.5...octomate-protocol-v0.0.6) (2026-12-31)


### Features

* **agents:** resolve providers and habitats per invocation ([#261](https://github.com/kalynnka/octomate/issues/261)) ([df1ac58](https://github.com/kalynnka/octomate/commit/df1ac589d97d17e09f756d415319e9950689a352))
* **desktop:** package Octomate for macOS and install integrations on demand ([#265](https://github.com/kalynnka/octomate/issues/265)) ([327992b](https://github.com/kalynnka/octomate/commit/327992bbc6f577aa8ce330a6db2f5d6404f8a07c))
* **desktop:** share the Octomate app and start a local service in Electron ([#255](https://github.com/kalynnka/octomate/issues/255)) ([9cd00cb](https://github.com/kalynnka/octomate/commit/9cd00cb9f1512544ae2dad56506355946c4cfded))
* **habitat:** add named habitats and macOS SRT workspace isolation ([#185](https://github.com/kalynnka/octomate/issues/185)) ([6b67720](https://github.com/kalynnka/octomate/commit/6b67720d12427304bc7482200f3bd4fcffa7a238))
* **habitat:** run agent harnesses in user sandboxes ([#181](https://github.com/kalynnka/octomate/issues/181)) ([6e4c720](https://github.com/kalynnka/octomate/commit/6e4c7209bc2bfd2888b2752ebf921881df15e063))
* **projects:** make projects user-owned ([#195](https://github.com/kalynnka/octomate/issues/195)) ([6440979](https://github.com/kalynnka/octomate/commit/644097958da30e81f01434927b9a7a2d4cbea94f))


### Bug Fixes

* **agents:** clarify handoffs, reply handles and MCP tool names ([#259](https://github.com/kalynnka/octomate/issues/259)) ([779cec8](https://github.com/kalynnka/octomate/commit/779cec820aa36bdb8d25236e3e9d08d86d668839))
* **codex:** resume native tailing after a prompt edit ([#245](https://github.com/kalynnka/octomate/issues/245)) ([2b24ae6](https://github.com/kalynnka/octomate/commit/2b24ae6085b7c3a7f8f6a90331fa83099933c26f))
* **files:** enforce attachment limits and guard channel uploads ([#250](https://github.com/kalynnka/octomate/issues/250)) ([5b0dfdf](https://github.com/kalynnka/octomate/commit/5b0dfdfc08ba576877cd859b2399aef65bc480c2))
* guard native attachment collection and preserve prompt context in Trunkline ([#247](https://github.com/kalynnka/octomate/issues/247)) ([ece66cd](https://github.com/kalynnka/octomate/commit/ece66cd72403ebdc504aae577593ff3d1a4be263))
* sync session titles and import native prompt attachments ([#243](https://github.com/kalynnka/octomate/issues/243)) ([f5ac20d](https://github.com/kalynnka/octomate/commit/f5ac20dab4182e48cb7498ea296eacfa9454e78a))

## [0.0.5](https://github.com/kalynnka/octomate/compare/octomate-protocol-v0.0.4...octomate-protocol-v0.0.5) (2026-10-29)


### Features

* **artifacts:** capture Codex widgets and embed them in Trunkline ([#143](https://github.com/kalynnka/octomate/issues/143)) ([9fdb7a3](https://github.com/kalynnka/octomate/commit/9fdb7a3bf4a3be6bed597c9822312737210c31a7))

## [0.0.4](https://github.com/kalynnka/octomate/compare/octomate-protocol-v0.0.3...octomate-protocol-v0.0.4) (2026-10-12)


### Features

* **gateway:** carry conversations across channels ([#115](https://github.com/kalynnka/octomate/issues/115)) ([1d48b5e](https://github.com/kalynnka/octomate/commit/1d48b5ed6108959cf7bf1bea8849e539571ac9d1))


### Performance Improvements

* **trunkline:** page a thread's messages from the newest and keep the open page in the address ([#122](https://github.com/kalynnka/octomate/issues/122)) ([d1770d3](https://github.com/kalynnka/octomate/commit/d1770d3fe5313e4d836c99fe659cb26c6dcf95ee))

## [0.0.3](https://github.com/kalynnka/octomate/compare/octomate-protocol-v0.0.2...octomate-protocol-v0.0.3) (2026-09-23)


### Features

* add documentation site and cross-platform deployment setup ([a55e043](https://github.com/kalynnka/octomate/commit/a55e043b3802715a3c206858ca47d3898a7cc085))
* add user-scoped MCPs, unified tentacles, and live control panels ([1336420](https://github.com/kalynnka/octomate/commit/1336420c097ff8cdbac7866e0a419c309af5e7ea))
* collect Codex session names and type JSON boundaries ([439f85d](https://github.com/kalynnka/octomate/commit/439f85d36faaa61f71814cfaf32551372693f2e4))
* collect Codex session names through the SDK ([3aead13](https://github.com/kalynnka/octomate/commit/3aead1367c82461efc3bbc0deab09c0cbb19d8c6))
* configure MCP presets through tentacle setup wizard ([a00e82b](https://github.com/kalynnka/octomate/commit/a00e82b8df1545237d854aec5b93ec5ccfef8ba3))
* unify tentacle configuration and OAuth flows ([931f10e](https://github.com/kalynnka/octomate/commit/931f10e6eaff6354767eba7c2f02e8f6d2ed0335))


### Documentation

* add module and class docstrings across the package ([6b9d7b4](https://github.com/kalynnka/octomate/commit/6b9d7b4a31a3e8adc564045bbec98ad1f3bcac06))
* preserve shared DeepSeek wire model descriptions ([3811a06](https://github.com/kalynnka/octomate/commit/3811a063678e14c204e902868aa79b843cb2dcde))

## [0.0.2](https://github.com/kalynnka/octomate/compare/octomate-protocol-v0.0.1...octomate-protocol-v0.0.2) (2026-09-06)


### Features

* add independent package releases and manual deployment ([9e4a7d7](https://github.com/kalynnka/octomate/commit/9e4a7d757b661310445441cabf770f1719de26fc))
* prepare package releases and manual deployment ([29e6522](https://github.com/kalynnka/octomate/commit/29e6522719a17adc4eb4b957efd0eb700d2afa27))
* release packages independently ([8b4e7d8](https://github.com/kalynnka/octomate/commit/8b4e7d8d7c4feab606a320a5f9e221858f95ea4f))
