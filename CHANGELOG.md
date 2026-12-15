# Changelog

## [1.0.2](https://github.com/Endika/specster/compare/specster-v1.0.1...specster-v1.0.2) (2026-12-15)


### Bug Fixes

* **repomap:** build parsers from get_language for tree-sitter-language-pack 2 ([c2f774a](https://github.com/Endika/specster/commit/c2f774a8ec7a1f69738cb503d088926b38cf5eaa))

## [1.0.1](https://github.com/Endika/specster/compare/specster-v1.0.0...specster-v1.0.1) (2026-12-05)


### Bug Fixes

* **evidence:** close the file descriptor when fstat fails ([7083580](https://github.com/Endika/specster/commit/7083580ebb7b1741909eeb4360bc5c786b6f07f6))

## [1.0.0](https://github.com/Endika/specster/compare/specster-v0.21.1...specster-v1.0.0) (2026-11-10)


### ⚠ BREAKING CHANGES

* **gemini:** follow google-genai 3 onto the v1 API

### Bug Fixes

* **gemini:** follow google-genai 3 onto the v1 API ([e438d9f](https://github.com/Endika/specster/commit/e438d9f84b465b1fcbdf9dd64bb8fdb8bc8cac12))

## [0.21.1](https://github.com/Endika/specster/compare/specster-v0.21.0...specster-v0.21.1) (2026-10-21)


### Documentation

* add the newer planners' spec-phase results ([0713461](https://github.com/Endika/specster/commit/071346118ce802e16941d6c402809317829ec26d))

## [0.21.0](https://github.com/Endika/specster/compare/specster-v0.20.2...specster-v0.21.0) (2026-10-21)


### Features

* price claude-fable-5-1, claude-sonnet-5-5 and claude-haiku-5-5 ([69af009](https://github.com/Endika/specster/commit/69af0096c6719226a688b5c6b17f95d74b5ef965))

## [0.20.2](https://github.com/Endika/specster/compare/specster-v0.20.1...specster-v0.20.2) (2026-10-16)


### Documentation

* replace gpt-5-mini example with gpt-5.6-terra ([6b281b2](https://github.com/Endika/specster/commit/6b281b28a688a17f178f29f5096498ca9a955c7a))

## [0.20.1](https://github.com/Endika/specster/compare/specster-v0.20.0...specster-v0.20.1) (2026-10-13)


### Bug Fixes

* **types:** annotate span attributes for opentelemetry 1.45.1 ([251826f](https://github.com/Endika/specster/commit/251826f165a29cbea37b74aa2e12f5112dac3e43))

## [0.20.0](https://github.com/Endika/specster/compare/specster-v0.19.0...specster-v0.20.0) (2026-10-04)


### Features

* accept spec lists a model sends as bulleted text ([ce6b398](https://github.com/Endika/specster/commit/ce6b398234eebcd6a03ccaf2832d94ea3631f0db))

## [0.19.0](https://github.com/Endika/specster/compare/specster-v0.18.4...specster-v0.19.0) (2026-10-04)


### Features

* install mise only when a build needs toolchains ([f6141eb](https://github.com/Endika/specster/commit/f6141eb70f265b130a8c339d869d3d87d14d0a99))

## [0.18.4](https://github.com/Endika/specster/compare/specster-v0.18.3...specster-v0.18.4) (2026-10-04)


### Bug Fixes

* say how the slot kept growing when a reap never converges ([e30d0f5](https://github.com/Endika/specster/commit/e30d0f5d1c65f34dbb567ae12fc78628f4e79006))

## [0.18.3](https://github.com/Endika/specster/compare/specster-v0.18.2...specster-v0.18.3) (2026-10-04)


### Documentation

* give the Datadog OTLP intake setup that was checked end to end ([5f6eddf](https://github.com/Endika/specster/commit/5f6eddffb4cd36aaa00d192b7fd3138f00f12d15))

## [0.18.2](https://github.com/Endika/specster/compare/specster-v0.18.1...specster-v0.18.2) (2026-10-04)


### Bug Fixes

* count captured pages next to requests in the evidence footer and metrics ([1e72ee9](https://github.com/Endika/specster/commit/1e72ee94891c61b373fd50440c56520521b5593d))


### Documentation

* give the measured costs of ai-evidence and ai-fix ([12572ec](https://github.com/Endika/specster/commit/12572eca50fa87c8c9e1d50dee79903b2695b1a4))

## [0.18.1](https://github.com/Endika/specster/compare/specster-v0.18.0...specster-v0.18.1) (2026-10-03)


### Bug Fixes

* send only Specster's token when the checkout kept its own ([3476792](https://github.com/Endika/specster/commit/3476792a89c1e381413a80b406640b70941e1a90))

## [0.18.0](https://github.com/Endika/specster/compare/specster-v0.17.0...specster-v0.18.0) (2026-10-03)


### Features

* apply a pull request's open review threads as commits on its branch ([c65acbe](https://github.com/Endika/specster/commit/c65acbe1d9d4240f1c338a1293605e57bdb23c1d))
* post before/after evidence on any pull request labelled ai-evidence ([6cf77b2](https://github.com/Endika/specster/commit/6cf77b2bd1a6d3ed94104a646e3671a78c05e63e))
* read pull requests, their review threads and reply to review comments ([6c47d1d](https://github.com/Endika/specster/commit/6c47d1d952739c73aa50013fc98ac2d573a41dca))
* refuse ai-fix on a branch whose rulesets require pull requests ([6a39517](https://github.com/Endika/specster/commit/6a39517a675270eeaf302fb4014e9f6dbb408fb4))
* route ai-evidence and ai-fix labels on same-repo pull requests ([ed2a22b](https://github.com/Endika/specster/commit/ed2a22bf77b425a89d05663d751395605ac8216c))


### Documentation

* explain ai-evidence and ai-fix on pull requests ([87670f4](https://github.com/Endika/specster/commit/87670f40d555fc885d1e51baab6770c89ac8e888))

## [0.17.0](https://github.com/Endika/specster/compare/specster-v0.16.0...specster-v0.17.0) (2026-10-03)


### Features

* tell the planner where the app is served and flag pages that answer with an error ([88fcd31](https://github.com/Endika/specster/commit/88fcd3188b9a366df57f96334655ee8cbfd6c34d))


### Bug Fixes

* escape pipes in table paths and bill a dead worker's metered spend ([48b6543](https://github.com/Endika/specster/commit/48b6543f21f760585ee5b80a9480f7b5a2071b8f))
* re-escape an old spec's objective in the pull request body ([e69fcf4](https://github.com/Endika/specster/commit/e69fcf4d22428e50a729a064c446f7f5320f2f76))

## [0.16.0](https://github.com/Endika/specster/compare/specster-v0.15.0...specster-v0.16.0) (2026-10-02)


### Features

* capture each page on desktop and mobile before and after the change ([7614b48](https://github.com/Endika/specster/commit/7614b4894ee21d16e0cd50a04d16a464d5cc1b8e))
* let a spec ask for before/after screenshots of pages ([ed9d6fa](https://github.com/Endika/specster/commit/ed9d6fa59843f65e20e0a7b7393515e2be6aa072))
* show before/after screenshots in the pull request ([5c558fd](https://github.com/Endika/specster/commit/5c558fd44fb8193654556aeb4ad7df7406612e09))

## [0.15.0](https://github.com/Endika/specster/compare/specster-v0.14.0...specster-v0.15.0) (2026-10-02)


### Features

* check the build's budget before every model turn ([fd7788d](https://github.com/Endika/specster/commit/fd7788d54a041bfe92a6ad78c377b61d9cf8807d))

## [0.14.0](https://github.com/Endika/specster/compare/specster-v0.13.0...specster-v0.14.0) (2026-10-02)


### Features

* delete the evidence branch once its last folder is removed ([cffa08e](https://github.com/Endika/specster/commit/cffa08e0e3b741d930d654a71fe1ac3682ed1740))

## [0.13.0](https://github.com/Endika/specster/compare/specster-v0.12.1...specster-v0.13.0) (2026-10-01)


### Features

* push a run's telemetry to an OTLP endpoint when one is set ([3b795c1](https://github.com/Endika/specster/commit/3b795c162ee00cd6dc8cec97758887d738893048))
* record each run's metrics as OTLP gauges ([6b6d4a9](https://github.com/Endika/specster/commit/6b6d4a9f9e06202ac25ef2361c05c3d66e457600))
* trace each run, model call, tool call and build step ([f1544e1](https://github.com/Endika/specster/commit/f1544e1095cc266cfe6cfb9af463310895ab2ead))


### Documentation

* explain how to send Specster's metrics and traces to Datadog or Grafana ([7d121c0](https://github.com/Endika/specster/commit/7d121c01474ef428b086bb2cb9c7a5376949f95d))
* say the final tests also gate the base commit ([b8fa019](https://github.com/Endika/specster/commit/b8fa019b5b06a57d6bec3020c7b9c4b9b5e123f0))

## [0.12.1](https://github.com/Endika/specster/compare/specster-v0.12.0...specster-v0.12.1) (2026-10-01)


### Documentation

* open the README with a minimal try-it setup and list every setting ([e6ba18e](https://github.com/Endika/specster/commit/e6ba18edc6f10110c3e4d9a28f67f9afde9a4892))

## [0.12.0](https://github.com/Endika/specster/compare/specster-v0.11.2...specster-v0.12.0) (2026-10-01)


### Features

* make Opus 5.5 the default worker ([51a4008](https://github.com/Endika/specster/commit/51a4008d37bcd3dc40d0fb98ee521e926c5ac1ff))

## [0.11.2](https://github.com/Endika/specster/compare/specster-v0.11.1...specster-v0.11.2) (2026-10-01)


### Documentation

* publish the harder build cases and model escalation results ([79f9dd3](https://github.com/Endika/specster/commit/79f9dd327f28d076ee343a2d7286137876571919))

## [0.11.1](https://github.com/Endika/specster/compare/specster-v0.11.0...specster-v0.11.1) (2026-10-01)


### Bug Fixes

* recheck the slot before reporting processes that survived the kill ([d5bf44a](https://github.com/Endika/specster/commit/d5bf44a4d7928feaef84a1328fe8ecdee039704c))

## [0.11.0](https://github.com/Endika/specster/compare/specster-v0.10.1...specster-v0.11.0) (2026-10-01)


### Features

* carry the approved evidence in the spec's hashed plan marker ([23bc6ed](https://github.com/Endika/specster/commit/23bc6ed3cce5e9175ed9d3bb8705465319486272))
* collect before and after evidence once the build is approved ([4f1f4b9](https://github.com/Endika/specster/commit/4f1f4b9157f8ddd36f0137e8adb2fa40ab0c8996))
* let the spec list HTTP requests as evidence when build.preview is set ([a75d0fb](https://github.com/Endika/specster/commit/a75d0fbdfe7dc7d263735895a86b2089c86cd4fe))
* publish files to an orphan evidence branch with a leased push ([2e3083f](https://github.com/Endika/specster/commit/2e3083fea77617c674f6f42bf07755fea28a6629))
* put the before and after evidence in the pull request ([868cfb3](https://github.com/Endika/specster/commit/868cfb3ddb80f78457a4339f58d9d32686d91d92))
* remove a pull request's evidence when it is closed ([f6936f8](https://github.com/Endika/specster/commit/f6936f8bb2056c8cc6400d64bca37f02d42facce))
* run a server in the sandbox and capture HTTP responses for evidence ([37f9398](https://github.com/Endika/specster/commit/37f939860d9b043a0b1cb88daa0c213e2576e80d))


### Bug Fixes

* bound evidence reads and never let normalize raise ([a3a27b1](https://github.com/Endika/specster/commit/a3a27b16eb8e312e789163ebec4822efc47b0ae9))
* keep evidence off runner proxies, print its unexpected errors and install toolchains for a preview ([9d906a6](https://github.com/Endika/specster/commit/9d906a63931e19689c7569387534a3245e573c2d))
* keep the run finishing when evidence upload or linking fails ([e8afd80](https://github.com/Endika/specster/commit/e8afd80075e05e69b4c0cc54a6ab914e9ae6efc9))
* raise GitHubError when a pull request update fails or never reaches GitHub ([8aed909](https://github.com/Endika/specster/commit/8aed9091a5b2ec9b5f9c51ca787f20622c268c55))
* refuse an evidence body too long for the spec comment ([9d725b4](https://github.com/Endika/specster/commit/9d725b441a8585fbc9a6a62ca388682d42542227))
* remove evidence from a throwaway repository instead of the checkout ([ac64b81](https://github.com/Endika/specster/commit/ac64b81ad9ce21ce508d62dda9d631793e370716))
* run the evidence cleanup from the default branch and only for this repository's pull requests ([a520ec1](https://github.com/Endika/specster/commit/a520ec1ff089c6e5a12110202e738096833c6a71))
* show deeply nested JSON as text instead of parsing it ([3bc9305](https://github.com/Endika/specster/commit/3bc930544f3f059a055a25cef53f93c1e4f612d4))
* show why an evidence request failed, stop a side whose server exited, and say why a response was cut ([dceec9e](https://github.com/Endika/specster/commit/dceec9e984657f5973eb072a2f3856bbc81b364f))


### Documentation

* add before/after evidence to the roadmap ([b129d77](https://github.com/Endika/specster/commit/b129d77bbd91a9f680652d6e6183fd5dc32b3018))

## [0.10.1](https://github.com/Endika/specster/compare/specster-v0.10.0...specster-v0.10.1) (2026-09-29)


### Bug Fixes

* say what each survivor of a sandbox kill is, and wait for D in the D-state test ([577f9cb](https://github.com/Endika/specster/commit/577f9cb31898e60ca0ac16d6a7fa2106e5fc92b8))

## [0.10.0](https://github.com/Endika/specster/compare/specster-v0.9.1...specster-v0.10.0) (2026-09-29)


### Features

* retry a failed or twice-blocked task once with an escalation model ([5feabc3](https://github.com/Endika/specster/commit/5feabc3811779175181c053a3cae29eadb2610cb))

## [0.9.1](https://github.com/Endika/specster/compare/specster-v0.9.0...specster-v0.9.1) (2026-09-29)


### Documentation

* publish the cost and quality benchmark results ([3f20478](https://github.com/Endika/specster/commit/3f2047890e4b1af296570ebc0274c5dd9cbaf9af))

## [0.9.0](https://github.com/Endika/specster/compare/specster-v0.8.1...specster-v0.9.0) (2026-09-28)


### Features

* install the toolchains a repository declares with mise, as an unprivileged slot ([c1a4921](https://github.com/Endika/specster/commit/c1a49219e60830bb55927720e9b9b29003829168))


### Documentation

* document the toolchain step and build.tools ([b348093](https://github.com/Endika/specster/commit/b34809354fa62c624428e187a811079e5f4f40e8))

## [0.8.1](https://github.com/Endika/specster/compare/specster-v0.8.0...specster-v0.8.1) (2026-09-28)


### Documentation

* make the README a short install, use and cost guide and move the reference to docs/ ([0b582c6](https://github.com/Endika/specster/commit/0b582c6a9b7ecb8ed45dd542d4408bbedd65e558))

## [0.8.0](https://github.com/Endika/specster/compare/specster-v0.7.0...specster-v0.8.0) (2026-09-28)


### Features

* **cli:** add --help flag to python -m specster ([ff90f11](https://github.com/Endika/specster/commit/ff90f116874ef0653b466605a0d87615d37ddf85))

## [0.7.0](https://github.com/Endika/specster/compare/specster-v0.6.0...specster-v0.7.0) (2026-09-28)


### Features

* stop a build whose tests already fail on the base, before any worker is paid ([931c387](https://github.com/Endika/specster/commit/931c38777347494ae9a135a305743f1b2d54ad76))


### Documentation

* explain the base test run and build.allow_failing_base ([f50d1fe](https://github.com/Endika/specster/commit/f50d1fecd5658b2f93da6d02ff5579ea346e2b4e))

## [0.6.0](https://github.com/Endika/specster/compare/specster-v0.5.9...specster-v0.6.0) (2026-09-28)


### Features

* cap tasks at five files in the planner prompt and flag bigger ones in the spec ([997d95c](https://github.com/Endika/specster/commit/997d95c9c76339b19ade354ba9108df05d29373e))

## [0.5.9](https://github.com/Endika/specster/compare/specster-v0.5.8...specster-v0.5.9) (2026-09-28)


### Bug Fixes

* give killed slot processes 30 s to exit, since a starved runner keeps them running ([df8a7c2](https://github.com/Endika/specster/commit/df8a7c2c6ca9988f337d5b221d65e7c05caf4b68))
* let sandbox slots read the tree-sitter grammars baked into the image ([5b8f4bd](https://github.com/Endika/specster/commit/5b8f4bd04fc7116a4efe5d9fd3ee7bd30fd00343))

## [0.5.8](https://github.com/Endika/specster/compare/specster-v0.5.7...specster-v0.5.8) (2026-09-28)


### Bug Fixes

* refuse a TMPDIR in build.test_env, which would reopen the shared /tmp ([0d6e139](https://github.com/Endika/specster/commit/0d6e1394159832ae059da9b6facf0a1ca7e07da6))


### Documentation

* explain why /tmp and /dev/shm stay shared between slots ([c3b9f93](https://github.com/Endika/specster/commit/c3b9f930c8864d71c8f3c912307d2076b04edb2a))

## [0.5.7](https://github.com/Endika/specster/compare/specster-v0.5.6...specster-v0.5.7) (2026-09-28)


### Bug Fixes

* stop running workers at their next turn once another hits a fatal error ([8f9cc3e](https://github.com/Endika/specster/commit/8f9cc3e207a1dfc60cf35a4b8db0bd80d6d1a166))

## [0.5.6](https://github.com/Endika/specster/compare/specster-v0.5.5...specster-v0.5.6) (2026-09-28)


### Bug Fixes

* stop the reviewer at the build's time limit like the workers ([b901c15](https://github.com/Endika/specster/commit/b901c1515422948cb1d421f2fb958e785db67bb0))


### Documentation

* say the time limit also stops the reviewer ([decb1b5](https://github.com/Endika/specster/commit/decb1b54b569f0e118a6d38effb1459f3336697f))

## [0.5.5](https://github.com/Endika/specster/compare/specster-v0.5.4...specster-v0.5.5) (2026-09-28)


### Bug Fixes

* keep the build's tasks, tests and skills in the footer of a failed run ([a0c993d](https://github.com/Endika/specster/commit/a0c993d54700860e75710989a131a5a4ee88f113))
* tell the planner to write spec fields as plain text, not JSON escapes ([f6aae19](https://github.com/Endika/specster/commit/f6aae1913dd15d93696a822e34ad985383465507))

## [0.5.4](https://github.com/Endika/specster/compare/specster-v0.5.3...specster-v0.5.4) (2026-09-28)


### Bug Fixes

* leave one-line code spans unescaped so GitHub shows what the model wrote ([6a539e3](https://github.com/Endika/specster/commit/6a539e399729617496aba4e3ad7e75019767202f))

## [0.5.3](https://github.com/Endika/specster/compare/specster-v0.5.2...specster-v0.5.3) (2026-09-28)


### Bug Fixes

* neutralise closing references hidden in Markdown links and autolinks ([ab541d6](https://github.com/Endika/specster/commit/ab541d6c24f672e600ca713b6cdfb1f4c3ad456d))

## [0.5.2](https://github.com/Endika/specster/compare/specster-v0.5.1...specster-v0.5.2) (2026-09-28)


### Documentation

* name roadmap milestones after their releases ([72c1dc3](https://github.com/Endika/specster/commit/72c1dc3082e7f31f779d60ec5232cccc3685aa13))

## [0.5.1](https://github.com/Endika/specster/compare/specster-v0.5.0...specster-v0.5.1) (2026-09-28)


### Documentation

* record the measured build costs from the dogfood runs ([6f653ec](https://github.com/Endika/specster/commit/6f653eca315fa41380eee44fb2d030237aec49f8))

## [0.5.0](https://github.com/Endika/specster/compare/specster-v0.4.4...specster-v0.5.0) (2026-09-28)


### Features

* author build commits with the bot's noreply email so GitHub shows its avatar ([4979929](https://github.com/Endika/specster/commit/4979929b2a7e4a541c415eba19ca46412d109f2c))


### Documentation

* explain the build commits' author email ([54d0639](https://github.com/Endika/specster/commit/54d063959d8a22dc4cdac3c32f5e962ff5b31374))

## [0.4.4](https://github.com/Endika/specster/compare/specster-v0.4.3...specster-v0.4.4) (2026-09-28)


### Bug Fixes

* refuse builds that change Specster's own config unless allowed ([df78f65](https://github.com/Endika/specster/commit/df78f6579e97e89ff55370b762fa55b4e4aa471c))


### Documentation

* document build.allow_config_changes ([6b44f01](https://github.com/Endika/specster/commit/6b44f01cb6fcb85251d9859644ab53d96ea27933))

## [0.4.3](https://github.com/Endika/specster/compare/specster-v0.4.2...specster-v0.4.3) (2026-09-28)


### Bug Fixes

* **cli:** reject unknown -- flags with usage and exit 2 ([11c963e](https://github.com/Endika/specster/commit/11c963e006659ecec6001267ebcf5ea17e73ebf2))

## [0.4.2](https://github.com/Endika/specster/compare/specster-v0.4.1...specster-v0.4.2) (2026-09-28)


### Bug Fixes

* run the image under tini so killed orphans are reaped during a build ([087aff1](https://github.com/Endika/specster/commit/087aff1add0f82b0d9e2879653194380629755d9))

## [0.4.1](https://github.com/Endika/specster/compare/specster-v0.4.0...specster-v0.4.1) (2026-09-28)


### Bug Fixes

* show a failed task's last test run in the build comment ([b3e5708](https://github.com/Endika/specster/commit/b3e5708484af49a02c2c6bd57ba897eca59216b9))

## [0.4.0](https://github.com/Endika/specster/compare/specster-v0.3.2...specster-v0.4.0) (2026-09-24)


### Features

* add the ai-build phase that builds the approved plan into a pull request ([00fc023](https://github.com/Endika/specster/commit/00fc023a22fe8d52ba145d99c72c94b7c093c01a))


### Documentation

* document the build phase, its isolation, permissions and refusals ([b1cf486](https://github.com/Endika/specster/commit/b1cf48672291253f838593a688c96190c24090eb))

## [0.3.2](https://github.com/Endika/specster/compare/specster-v0.3.1...specster-v0.3.2) (2026-09-24)


### Documentation

* add a full reference of the action's inputs, output and keyless providers ([0ba84cd](https://github.com/Endika/specster/commit/0ba84cdb23997a7cdafcfe97ca995e25155562f9))

## [0.3.1](https://github.com/Endika/specster/compare/specster-v0.3.0...specster-v0.3.1) (2026-09-24)


### Performance Improvements

* **llm:** cache the whole conversation with a breakpoint on the newest message ([7e30663](https://github.com/Endika/specster/commit/7e306633057e93d12834efc8fedde11b003aa635))

## [0.3.0](https://github.com/Endika/specster/compare/specster-v0.2.0...specster-v0.3.0) (2026-09-24)


### Features

* **skills:** load every skill of the phase by default ([9bc7708](https://github.com/Endika/specster/commit/9bc7708fbbb0468a3421a66106ac07602a907742))

## [0.2.0](https://github.com/Endika/specster/compare/specster-v0.1.2...specster-v0.2.0) (2026-09-24)


### Features

* **persona:** add a concise style and a question cap for shorter comments ([2006a39](https://github.com/Endika/specster/commit/2006a39cacfb955ef310a97e40fd67f14b839b13))

## [0.1.2](https://github.com/Endika/specster/compare/specster-v0.1.1...specster-v0.1.2) (2026-09-24)


### Bug Fixes

* **release:** publish vX.Y.Z image and git tags that action.yml points to ([2332b99](https://github.com/Endika/specster/commit/2332b99f6a3c80055d547b749030346bcdf475d6))

## [0.1.1](https://github.com/Endika/specster/compare/specster-v0.1.0...specster-v0.1.1) (2026-09-24)


### Documentation

* shrink the mascot to sit next to the title ([6b653b8](https://github.com/Endika/specster/commit/6b653b8aede296aad7b986d8e6786c4076074f26))

## 0.1.0 (2026-09-24)


### Features

* **agent:** add provider-neutral chat interface and the submit-terminated tool loop ([74c94a9](https://github.com/Endika/specster/commit/74c94a9f10ab693485f00534389108a21a21d317))
* **config:** add validated config schema and loader ([b0c928e](https://github.com/Endika/specster/commit/b0c928eb9b695c90d7643a9ccbf8783da97ad8f3))
* **event:** parse issue label and dispatch triggers with bot guard ([df5922e](https://github.com/Endika/specster/commit/df5922ef2be7a3fca4e122739b58b8cd83ebda5a))
* **github:** add issue tracker port and REST adapter ([04fae21](https://github.com/Endika/specster/commit/04fae211a8157451a10db3bd451b151abce90cce))
* **llm:** add Anthropic, Bedrock and Vertex Claude adapters with replayed contract test ([ab72553](https://github.com/Endika/specster/commit/ab72553885015a74f0063f5f1da4e6e64fb04dd3))
* **llm:** add Gemini and Vertex Gemini adapters with backoff ([339845f](https://github.com/Endika/specster/commit/339845f95eec2a852de7f633f7ccc88a16664804))
* **llm:** add OpenAI, OpenAI-compatible and Azure OpenAI adapters ([a97a524](https://github.com/Endika/specster/commit/a97a524ad98698ccffab7e5c3c487830c7b3b52b))
* **metrics:** add pricing, run metrics marker and budget sum ([13d573c](https://github.com/Endika/specster/commit/13d573ca624b3ad61632e2a3691e83ff25786733))
* **plan:** validate task graph and serialize tasks that share files ([22ed666](https://github.com/Endika/specster/commit/22ed666129c1317b8c414b082ed9efeed2c3add9))
* **render:** render questions, spec, error and budget comments with metrics ([cabb64d](https://github.com/Endika/specster/commit/cabb64de2429ae307325f4b99e35b04f6284d08d))
* **repomap:** map files and top-level symbols with a reported token cap ([b14ae5c](https://github.com/Endika/specster/commit/b14ae5c25b00b271154488aa0f550155113d2f43))
* **run:** orchestrate the spec phase end to end ([da626b4](https://github.com/Endika/specster/commit/da626b4b00ac68d3314cd6024f159876ca5932e8))
* **sanitize:** strip and report hidden HTML comments and invisible characters ([d5647ef](https://github.com/Endika/specster/commit/d5647efbfb8287aa164dcdb552d4ef0d3df0f999))
* **schemas:** add questions and spec submission schemas ([22b5554](https://github.com/Endika/specster/commit/22b55547391895057ce33746e43ce6fac9815ffc))
* **skills:** discover, pin and phase project skills ([0918d73](https://github.com/Endika/specster/commit/0918d73973e185d77cbe9ac15269fa2f74c08250))
* **thread:** build the trusted issue snapshot the agent reads ([7e431f6](https://github.com/Endika/specster/commit/7e431f6a89ddd991fa6ee9fe413d2438bb50feec))
* **workspace:** add jailed list, read and grep tools ([0d73446](https://github.com/Endika/specster/commit/0d73446262fc79db9da9c3b3534e34e852532e5d))


### Bug Fixes

* **agent:** bill the usage of failed model runs against the issue budget ([1508b99](https://github.com/Endika/specster/commit/1508b993c33204619b3c4c0870ba867623df3a2e))
* **agent:** return argument type errors to the model ([1de3853](https://github.com/Endika/specster/commit/1de38537321a9b581a2ea77ad64cfbdc3060e01c))
* **docker:** run with a safe sys.path so repo files cannot shadow our imports ([f232b14](https://github.com/Endika/specster/commit/f232b14956962f9425cbf1922514ea2720e7ed53))
* **llm:** reject base_url where the provider cannot use it ([6a5c498](https://github.com/Endika/specster/commit/6a5c498183e403ae9febe8299b864c5ec8a5884b))
* **llm:** surface OpenAI refusals and missing Azure keys ([d45cb02](https://github.com/Endika/specster/commit/d45cb02ed40711fed1d7234030d594cbd69ec077))
* **metrics:** trust only the last marker of a Specster comment and reject negative values ([62988b7](https://github.com/Endika/specster/commit/62988b744c7e04f3f9375a5b1e1a55bac8e0c1c6))
* **plan:** prefix mermaid node ids so task ids like end cannot break the graph ([8fcdcef](https://github.com/Endika/specster/commit/8fcdcef1d59282d5ca61da6e0e408f5411c2d2d8))
* **render:** cap the hidden content quoted in a comment and report the cut ([ce291cd](https://github.com/Endika/specster/commit/ce291cdee23db70902bc601fc063b38657c6c29d))
* **render:** escape model prose, clean code spans, show task descriptions and sanitize own comments ([37b1357](https://github.com/Endika/specster/commit/37b1357ca2c33345ef522c70a28a3e1bef7888a4))
* **render:** fence the mermaid plan so task titles cannot break it ([e91c890](https://github.com/Endika/specster/commit/e91c890b53253bdaa8109d399b9882970245d614))
* **render:** mark the files-read list when more than ten were read ([e049f8c](https://github.com/Endika/specster/commit/e049f8c851762dcc569c476f62467ea549504b63))
* **run:** bill the real cost when a label call fails after the reply ([30a623a](https://github.com/Endika/specster/commit/30a623ad884c81b81ef1641f46fa1555f65cfe2e))
* **run:** clear the trigger label even when the error comment cannot be posted ([7bc7dfd](https://github.com/Endika/specster/commit/7bc7dfda2e43eedd6a165cd17de9eb6339555239))
* **run:** remove the ready label when a run ends in questions ([41bab64](https://github.com/Endika/specster/commit/41bab643c85c97037cefe8a56820525e1f577410))
* **run:** write outcome=skipped for events that are not for Specster ([ae1f635](https://github.com/Endika/specster/commit/ae1f635b0e888973062ac7ba5476b1846e99e758))
* **sanitize:** strip every format character, tag characters and variation selectors, and sanitize the title ([6155166](https://github.com/Endika/specster/commit/6155166839263a986db44b47463b6eb14d4a8b7a))
* **sanitize:** write invisible character ranges as ASCII escapes ([7f7ef38](https://github.com/Endika/specster/commit/7f7ef3860e6c2ed8bdd3eecb1a57c320020229ff))
* **skills:** confine skill files to the repository and tolerate bad frontmatter ([ff7e126](https://github.com/Endika/specster/commit/ff7e1265cdeefe2257d47852ed2e14bec513a6d9))
* **thread:** defuse framing tags inside thread bodies ([819c7f4](https://github.com/Endika/specster/commit/819c7f4ebe347c001bf08e7cb2296f21e5b44746))
* **thread:** frame the thread with a per-run nonce instead of filtering tags ([542311e](https://github.com/Endika/specster/commit/542311e3d6fc428461e22e2293b3908e9a0961a3))
* **thread:** keep the hidden content Specster quoted out of the next round ([b3280ec](https://github.com/Endika/specster/commit/b3280ecf88f87441ea7fc76e06770cd8ff5790c4))
* **thread:** trust the issue author's answers by default with trust.issue_author ([979b741](https://github.com/Endika/specster/commit/979b7417bd19d55421454eb55b4193fe8b15abc9))
* **workspace:** cap list_dir at 500 entries and report the cut ([23b5a3a](https://github.com/Endika/specster/commit/23b5a3a7a446d2c55d53d7bf55632677d2da3a8f))
* **workspace:** hide gha-creds files from the agent and point Google credentials at the mounted copy ([5a9bd31](https://github.com/Endika/specster/commit/5a9bd31b6e75cb4f27dd799ebe70ff99f71b3882))
* **workspace:** report cut lines and skip oversized files ([bb6ee87](https://github.com/Endika/specster/commit/bb6ee87df1451f124949c576cf19eac7ccfb7d5e))


### Documentation

* count four api key inputs and note that renaming labels.spec needs the job if too ([aa778bc](https://github.com/Endika/specster/commit/aa778bc9eb12d63a675a693f8f18d62596fc899c))
* say plainly that keyless Azure needs service-principal env vars in v0.1 ([7294bd7](https://github.com/Endika/specster/commit/7294bd7424182e1bdea51ed593ffdb907db0fffa))
* write the README ([ff39add](https://github.com/Endika/specster/commit/ff39add160be6aa973a6f489f0afb69e7911c159))
