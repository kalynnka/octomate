# Changelog

## [0.0.8](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.7...octomate-cli-v0.0.8) (2026-12-31)


### Features

* add habitat SSH access and timeline message search ([#240](https://github.com/kalynnka/octomate/issues/240)) ([a2736cc](https://github.com/kalynnka/octomate/commit/a2736cc30f287950b7505101b02c7dfbd8fe3a0e))
* **agents:** resolve providers and habitats per invocation ([#261](https://github.com/kalynnka/octomate/issues/261)) ([df1ac58](https://github.com/kalynnka/octomate/commit/df1ac589d97d17e09f756d415319e9950689a352))
* **app:** add app updates, agent rediscovery, and habitat setup ([#267](https://github.com/kalynnka/octomate/issues/267)) ([e44fd94](https://github.com/kalynnka/octomate/commit/e44fd94d603b84e82c957e31f87ee47a8819d229))
* authorize native harnesses and CLI clients with OAuth ([#184](https://github.com/kalynnka/octomate/issues/184)) ([69936fb](https://github.com/kalynnka/octomate/commit/69936fb0fd9d28a9c867417bf6d4529da096b757))
* compose owned project workspaces across habitats ([#203](https://github.com/kalynnka/octomate/issues/203)) ([052307e](https://github.com/kalynnka/octomate/commit/052307ee385c72d13cd627900e1204b280ea334c))
* connect saved MCP Apps to authenticated server operations ([#218](https://github.com/kalynnka/octomate/issues/218)) ([7b3a810](https://github.com/kalynnka/octomate/commit/7b3a810e36520c8977c9cb534f6bdaea6d3f54c4))
* **desktop:** package Octomate for macOS and install integrations on demand ([#265](https://github.com/kalynnka/octomate/issues/265)) ([327992b](https://github.com/kalynnka/octomate/commit/327992bbc6f577aa8ce330a6db2f5d6404f8a07c))
* **desktop:** share the Octomate app and start a local service in Electron ([#255](https://github.com/kalynnka/octomate/issues/255)) ([9cd00cb](https://github.com/kalynnka/octomate/commit/9cd00cb9f1512544ae2dad56506355946c4cfded))
* **files:** clean up expired uploads and superseded transcripts ([#258](https://github.com/kalynnka/octomate/issues/258)) ([44593ef](https://github.com/kalynnka/octomate/commit/44593efeb5e1f3ab39d31692f5c3ab01a3d02b64))
* **habitat:** add named habitats and macOS SRT workspace isolation ([#185](https://github.com/kalynnka/octomate/issues/185)) ([6b67720](https://github.com/kalynnka/octomate/commit/6b67720d12427304bc7482200f3bd4fcffa7a238))
* **habitat:** run agent harnesses in user sandboxes ([#181](https://github.com/kalynnka/octomate/issues/181)) ([6e4c720](https://github.com/kalynnka/octomate/commit/6e4c7209bc2bfd2888b2752ebf921881df15e063))
* **projects:** make projects user-owned ([#195](https://github.com/kalynnka/octomate/issues/195)) ([6440979](https://github.com/kalynnka/octomate/commit/644097958da30e81f01434927b9a7a2d4cbea94f))


### Bug Fixes

* **agents:** clarify handoffs, reply handles and MCP tool names ([#259](https://github.com/kalynnka/octomate/issues/259)) ([779cec8](https://github.com/kalynnka/octomate/commit/779cec820aa36bdb8d25236e3e9d08d86d668839))
* **agents:** update Claude, Codex and DSH runtime compatibility ([#248](https://github.com/kalynnka/octomate/issues/248)) ([60cb949](https://github.com/kalynnka/octomate/commit/60cb94910f210a07248f43e787f5ce68d36ea833))
* **cli:** handle interleaved Codex MCP tables ([#233](https://github.com/kalynnka/octomate/issues/233)) ([8f7b9cd](https://github.com/kalynnka/octomate/commit/8f7b9cd89bab12f6d48e633f19ba16614c6d5e2c))
* **codex:** resume native tailing after a prompt edit ([#245](https://github.com/kalynnka/octomate/issues/245)) ([2b24ae6](https://github.com/kalynnka/octomate/commit/2b24ae6085b7c3a7f8f6a90331fa83099933c26f))
* enable Astra 6.2 in Octomate and stabilize release tests ([#180](https://github.com/kalynnka/octomate/issues/180)) ([6ef646c](https://github.com/kalynnka/octomate/commit/6ef646cf05fea2a07dc78f04182571482175bc3b))
* **files:** enforce attachment limits and guard channel uploads ([#250](https://github.com/kalynnka/octomate/issues/250)) ([5b0dfdf](https://github.com/kalynnka/octomate/commit/5b0dfdfc08ba576877cd859b2399aef65bc480c2))
* guard native attachment collection and preserve prompt context in Trunkline ([#247](https://github.com/kalynnka/octomate/issues/247)) ([ece66cd](https://github.com/kalynnka/octomate/commit/ece66cd72403ebdc504aae577593ff3d1a4be263))
* **habitats:** isolate agent profiles and protect credentials across harnesses ([#238](https://github.com/kalynnka/octomate/issues/238)) ([da18b0d](https://github.com/kalynnka/octomate/commit/da18b0dabd280f1ffe1f9632decc249c3731a7b9))
* handle large DeepSeek history snapshots ([#172](https://github.com/kalynnka/octomate/issues/172)) ([5372e97](https://github.com/kalynnka/octomate/commit/5372e97d0ccacd6c1392384f8a3fb15f10149dc3))
* remove runtime and test resource warnings ([#188](https://github.com/kalynnka/octomate/issues/188)) ([247abad](https://github.com/kalynnka/octomate/commit/247abad19be849b2765419e0584f63c520a8acbb))
* sync session titles and import native prompt attachments ([#243](https://github.com/kalynnka/octomate/issues/243)) ([f5ac20d](https://github.com/kalynnka/octomate/commit/f5ac20dab4182e48cb7498ea296eacfa9454e78a))
* use habitat-local paths for managed sbx workspaces ([#206](https://github.com/kalynnka/octomate/issues/206)) ([1d6b55b](https://github.com/kalynnka/octomate/commit/1d6b55bbc808f983e5ae156e1aa079ccbd7f7556))

## [0.0.7](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.6...octomate-cli-v0.0.7) (2026-11-07)


### Features

* **trunkline:** group agent activity and unify native session identity ([#168](https://github.com/kalynnka/octomate/issues/168)) ([6cba29b](https://github.com/kalynnka/octomate/commit/6cba29b0b18a049edabe4e8bfeacd14d73ab4e44))

## [0.0.6](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.5...octomate-cli-v0.0.6) (2026-10-29)


### Features

* **artifacts:** capture Codex widgets and embed them in Trunkline ([#143](https://github.com/kalynnka/octomate/issues/143)) ([9fdb7a3](https://github.com/kalynnka/octomate/commit/9fdb7a3bf4a3be6bed597c9822312737210c31a7))

## [0.0.5](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.4...octomate-cli-v0.0.5) (2026-10-17)


### Features

* publish native session turns on the nerve ([#135](https://github.com/kalynnka/octomate/issues/135)) ([e21c104](https://github.com/kalynnka/octomate/commit/e21c104f42ab98708a16a99bf1d38651b8669a72))

## [0.0.4](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.3...octomate-cli-v0.0.4) (2026-10-12)


### Features

* **gateway:** carry conversations across channels ([#115](https://github.com/kalynnka/octomate/issues/115)) ([1d48b5e](https://github.com/kalynnka/octomate/commit/1d48b5ed6108959cf7bf1bea8849e539571ac9d1))


### Bug Fixes

* **cli:** wait for macOS process reaping during restart ([c5b19dd](https://github.com/kalynnka/octomate/commit/c5b19dda3d8212c449ce78e76e16b9cc9d4b96e2))
* **cli:** wait for macOS process reaping during restart ([5589838](https://github.com/kalynnka/octomate/commit/55898381df80046c31205dc96e04dab0459bb91f))
* deduplicate native resumes and authenticate DeepSeek ingestion ([#101](https://github.com/kalynnka/octomate/issues/101)) ([816622e](https://github.com/kalynnka/octomate/commit/816622e3fd7ce01e7ce3580203bbfc886fbd62ff))
* harden secret files and update multipart dependency ([#110](https://github.com/kalynnka/octomate/issues/110)) ([f0bdf54](https://github.com/kalynnka/octomate/commit/f0bdf54194f228d1be1955c51675ec2ff026c378))


### Performance Improvements

* **trunkline:** page a thread's messages from the newest and keep the open page in the address ([#122](https://github.com/kalynnka/octomate/issues/122)) ([d1770d3](https://github.com/kalynnka/octomate/commit/d1770d3fe5313e4d836c99fe659cb26c6dcf95ee))

## [0.0.3](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.2...octomate-cli-v0.0.3) (2026-09-23)


### Features

* add agent tracing and reduce response latency ([a3904b3](https://github.com/kalynnka/octomate/commit/a3904b3fbe4323d5727812337f04a2c60d2ab3ea))
* add documentation site and cross-platform deployment setup ([a55e043](https://github.com/kalynnka/octomate/commit/a55e043b3802715a3c206858ca47d3898a7cc085))
* add invite-only user accounts and API token authentication ([05cbc80](https://github.com/kalynnka/octomate/commit/05cbc80c78794c52ba7569de96e39175dfbe8a59))
* add invite-only user accounts and Trunkline authentication ([93d4269](https://github.com/kalynnka/octomate/commit/93d426904dac9930a29fe0fada719c4a66c42f4e))
* add macOS GUI service CLI management ([2e3890d](https://github.com/kalynnka/octomate/commit/2e3890db275d2c5d4806b2d8f2544ae9b4f309d9))
* add macOS service initialization and GUI management ([eebffdc](https://github.com/kalynnka/octomate/commit/eebffdcefd658d013385c44c96d217edf9975f70))
* add password recovery and fix account sign-out ([16c42f3](https://github.com/kalynnka/octomate/commit/16c42f3eaee98a9f6ab6c7f5a7e13fa37f7a4a36))
* add user-scoped MCPs, unified tentacles, and live control panels ([1336420](https://github.com/kalynnka/octomate/commit/1336420c097ff8cdbac7866e0a419c309af5e7ea))
* bundle Claude MCP and hooks as a plugin ([174b5a5](https://github.com/kalynnka/octomate/commit/174b5a585e86b050fd17c2d713979c972f87ccc1))
* bundle Codex MCP and hooks as a plugin ([a413907](https://github.com/kalynnka/octomate/commit/a413907b2b0b3fb265d6983fc102cc472c112f93))
* collect Codex session names and type JSON boundaries ([439f85d](https://github.com/kalynnka/octomate/commit/439f85d36faaa61f71814cfaf32551372693f2e4))
* collect Codex session names through the SDK ([3aead13](https://github.com/kalynnka/octomate/commit/3aead1367c82461efc3bbc0deab09c0cbb19d8c6))
* configure MCP presets through tentacle setup wizard ([a00e82b](https://github.com/kalynnka/octomate/commit/a00e82b8df1545237d854aec5b93ec5ccfef8ba3))
* discover harness models and bind channels to agents ([904ee07](https://github.com/kalynnka/octomate/commit/904ee07ef66cf24644b4f024d6bde5f0d20de2af))
* expose agent-owned permission modes and Codex presets ([fbeaf5a](https://github.com/kalynnka/octomate/commit/fbeaf5a516aafccb4ee1d6d8f34e57d2194e6215))
* expose agent-specific permission modes and picker ([86ef03b](https://github.com/kalynnka/octomate/commit/86ef03b455c7d5181405c751d04da7920f51fbf5))
* install configured MCP tentacles per user ([fedc307](https://github.com/kalynnka/octomate/commit/fedc30741324a7ee03187e1a534980b2822854f3))
* link channel profiles to Octomate accounts ([6c31698](https://github.com/kalynnka/octomate/commit/6c31698f6abbf57a3554a446fc118db63865dfb1))
* prepare Linux and Docker deployments with separate Trunkline container ([f2bcbc8](https://github.com/kalynnka/octomate/commit/f2bcbc89ca57963e58a253fb09664c73ad124c46))
* scaffold macOS service installations with init wizard ([e8a57d8](https://github.com/kalynnka/octomate/commit/e8a57d841c6f43964d7a0d233aba9842c02e927b))
* select tentacles by capability before wizard setup ([90bfc72](https://github.com/kalynnka/octomate/commit/90bfc72d918bbd31ba806c5ce798a8dc2ed82642))
* unify tentacle configuration and OAuth flows ([931f10e](https://github.com/kalynnka/octomate/commit/931f10e6eaff6354767eba7c2f02e8f6d2ed0335))


### Bug Fixes

* align driven agent MCP and telemetry ([09308f7](https://github.com/kalynnka/octomate/commit/09308f739c7f9e973afa1308baee9093c7e5e25a))
* clarify password errors and correct debug entry points ([4914d01](https://github.com/kalynnka/octomate/commit/4914d01ac28b2e1fa061fce29cf096cef7f99d98))
* ignore unknown configuration keys ([0d00b94](https://github.com/kalynnka/octomate/commit/0d00b9450a2396218cae66a4aaecc723242381cd))
* isolate driven Claude and Codex extensions ([2271b97](https://github.com/kalynnka/octomate/commit/2271b973ac83e9bc53e77484be6dabf0075863f4))
* isolate driven DSH runtime and remove ingest exclusions ([3fc6d5e](https://github.com/kalynnka/octomate/commit/3fc6d5ee6c2a4826218d6baeda7cecedf8aa9262))
* isolate tail runtime files by config scope ([e9d7c75](https://github.com/kalynnka/octomate/commit/e9d7c75d898cd3d7ea1195049d68d89fe1c39b65))
* keep hooks reachable throughout tentacle lifecycle ([7bac7f3](https://github.com/kalynnka/octomate/commit/7bac7f35bfc7c5d205c427eaa3eade5cbc42632a))
* support authenticated dsh Remote API ([0d80882](https://github.com/kalynnka/octomate/commit/0d808825d4b4cb94796c95f16e005fb060224b9c))
* update DSH Remote API and isolate driven harness extensions ([64d7e9e](https://github.com/kalynnka/octomate/commit/64d7e9e8d0e675a741c1d2f8e0bc10abaf266181))


### Performance Improvements

* reduce conversation and channel startup latency ([e464a17](https://github.com/kalynnka/octomate/commit/e464a17dd556a7b7045c4aaf81e2d557a6f87299))


### Documentation

* add module and class docstrings across the package ([6b9d7b4](https://github.com/kalynnka/octomate/commit/6b9d7b4a31a3e8adc564045bbec98ad1f3bcac06))

## [0.0.2](https://github.com/kalynnka/octomate/compare/octomate-cli-v0.0.1...octomate-cli-v0.0.2) (2026-09-06)


### Features

* add independent package releases and manual deployment ([9e4a7d7](https://github.com/kalynnka/octomate/commit/9e4a7d757b661310445441cabf770f1719de26fc))
* commit turns at Stop and drain the remote tail per turn ([557b9d0](https://github.com/kalynnka/octomate/commit/557b9d01b207d47d12db7c24a73a4d628027b0bf))
* DeepSeek Harness agent tentacle with native-session ingest ([25e1970](https://github.com/kalynnka/octomate/commit/25e19703cc68db962d3423af6b8fcdf835fde6b3))
* every configured credential names a person ([77df91c](https://github.com/kalynnka/octomate/commit/77df91ce83762e5f386b66b8312295dbd8ffaebb))
* give every thread its own workspace ([f4a99f2](https://github.com/kalynnka/octomate/commit/f4a99f2eb6915e126e4706f2ccaf01acb9a186c3))
* give the client its own config file and decouple it from the server ([4ad740c](https://github.com/kalynnka/octomate/commit/4ad740cdc6c797deca940f0e0b62bd599dff839d))
* ingest claude through the stream only ([ea6928f](https://github.com/kalynnka/octomate/commit/ea6928fb03d5c2d02f58f0485ca21ccc5a539b9e))
* ingest codex through the stream only and settle turns at Stop ([3ee47eb](https://github.com/kalynnka/octomate/commit/3ee47eb1fe470cbd699a87ce42c563ec4eea5a51))
* ingest native dsh sessions through hooks and a gateway-reading tail ([f467621](https://github.com/kalynnka/octomate/commit/f467621254db127c57bafb21d9ad2687236fcfdd))
* install the gateway MCP config with one verb-first command ([7490012](https://github.com/kalynnka/octomate/commit/74900124ef9414739deb0d25417511dc6edebdc2))
* manage plist server startup and upgrades from CLI ([e846b2f](https://github.com/kalynnka/octomate/commit/e846b2f742fcea7afd42a99ec22f800558090526))
* one credential, minted on the client and registered by hand ([6c39305](https://github.com/kalynnka/octomate/commit/6c39305625b91e24e00e8ca84f553af709d624d6))
* one MCP server named octomate for every agent ([b3c9e75](https://github.com/kalynnka/octomate/commit/b3c9e75aa3fb80a583ea1b35bcf657b225a07775))
* prepare package releases and manual deployment ([29e6522](https://github.com/kalynnka/octomate/commit/29e6522719a17adc4eb4b957efd0eb700d2afa27))
* promote the hook secret to the deployment's one secret ([873380e](https://github.com/kalynnka/octomate/commit/873380e85e6fd57589297dba39ac38465c0ec7b6))
* release packages independently ([8b4e7d8](https://github.com/kalynnka/octomate/commit/8b4e7d8d7c4feab606a320a5f9e221858f95ea4f))
* resolve the hook target from OCTOMATE_URL at fire time ([4b2cb0a](https://github.com/kalynnka/octomate/commit/4b2cb0ac2baf56b1392aeefca369b552757f3a83))
* scope the claude mcp config to local, user, or project ([da1f5dc](https://github.com/kalynnka/octomate/commit/da1f5dc1433a5da0df69943259fcf73b5d948618))
* serve the MCP servers from the Octomate app behind the secret ([a77b9dc](https://github.com/kalynnka/octomate/commit/a77b9dc2b41783a985d1d1562c9ccdbd1e67f2cb))
* stream remote Codex rollouts over the transcript stream ([900c769](https://github.com/kalynnka/octomate/commit/900c7695795ff46ff850dc88b431d430abf63c41))
* stream remote native-session transcripts over the hook pipe ([0d199b7](https://github.com/kalynnka/octomate/commit/0d199b7e318817e5fb5b9443884ec78ce81f6fa3))
* stream-only native session ingest (OCTO-41) ([661a0db](https://github.com/kalynnka/octomate/commit/661a0db010950cc510a6c415ca16b088ff29c211))
* wire driven Codex turns to the served gateway MCP endpoint ([b640975](https://github.com/kalynnka/octomate/commit/b640975b7fd241a60bfd64e90775b111f2428588))


### Bug Fixes

* a driven codex turn speaks as its kicker or not at all ([e0c0700](https://github.com/kalynnka/octomate/commit/e0c0700a01b40c63f8f44735f3f225747bcf068f))
