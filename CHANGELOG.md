# Changelog

## [0.9.0](https://github.com/agenticcodingops/software-factory/compare/v0.8.0...v0.9.0) (2026-12-23)


### Features

* **move:** release evidence at cutover, superseded fence receipts and restore evidence at authorize (issues 97, 98, 99) ([#134](https://github.com/agenticcodingops/software-factory/issues/134)) ([629ecf0](https://github.com/agenticcodingops/software-factory/commit/629ecf0fffa95a9f57233c3ae1fa25bfe62d9239))


### Bug Fixes

* **tailnet:** read the Tailscale operator from tailnet_operator_login ([#138](https://github.com/agenticcodingops/software-factory/issues/138)) ([5c580de](https://github.com/agenticcodingops/software-factory/commit/5c580deaeae9fce7cd48a3b5208793bba1ac4fd8))
* **teardown:** remove a host whose first install stopped before the join ([#140](https://github.com/agenticcodingops/software-factory/issues/140)) ([bc599e6](https://github.com/agenticcodingops/software-factory/commit/bc599e6fced7b8252f0d716ec8faa4dd45993506))

## [0.8.0](https://github.com/agenticcodingops/software-factory/compare/v0.7.1...v0.8.0) (2026-12-18)


### Features

* **kit:** journal completion, join-tailnet policy receipt and recovery-tag removal (issue 83 P-E, P-F, P-L) ([#118](https://github.com/agenticcodingops/software-factory/issues/118)) ([7273196](https://github.com/agenticcodingops/software-factory/commit/72731965e40ff1c5325472879997a827e384e618))
* **kit:** staged fetch, restored-VM re-authorization and tailnet device delete, disabled (issue 83 P-S, P-T, P-U) ([#121](https://github.com/agenticcodingops/software-factory/issues/121)) ([1711c3a](https://github.com/agenticcodingops/software-factory/commit/1711c3aa863397ec31826b33a8e50314df9285b6))


### Bug Fixes

* **release:** attach kit assets to a draft release, then publish it ([#119](https://github.com/agenticcodingops/software-factory/issues/119)) ([c4a8d20](https://github.com/agenticcodingops/software-factory/commit/c4a8d20f17633d21f31b90fc25d8425acb46a8f2))

## [0.7.1](https://github.com/agenticcodingops/software-factory/compare/v0.7.0...v0.7.1) (2026-12-15)


### Bug Fixes

* **bootstrap:** enforce create-only against the bootstrap branch base ([#111](https://github.com/agenticcodingops/software-factory/issues/111)) ([d3e73c3](https://github.com/agenticcodingops/software-factory/commit/d3e73c39a2e01eb930ef6acc2613e90c01e429d0))
* **ci:** scope the vulnerability scan against the merge commit's parent ([#115](https://github.com/agenticcodingops/software-factory/issues/115)) ([1156eec](https://github.com/agenticcodingops/software-factory/commit/1156eec64cd560bbb99daaef04f1ab3fecde5a40))
* **monitor:** cancel a waiting run only when its target is known ([#112](https://github.com/agenticcodingops/software-factory/issues/112)) ([3d9ebd5](https://github.com/agenticcodingops/software-factory/commit/3d9ebd59604021432f5cad7bb6dbb925bc6d31b1))
* **power:** bind automatic stops to their session and verify stop completion ([#116](https://github.com/agenticcodingops/software-factory/issues/116)) ([22d9f72](https://github.com/agenticcodingops/software-factory/commit/22d9f72c7ef4353688e796cbfc296dcf8ddc9840))

## [0.7.0](https://github.com/agenticcodingops/software-factory/compare/v0.6.0...v0.7.0) (2026-12-14)


### Features

* **template:** instance template callers with release substitution at init and a grouped Renovate preset (WP6 PR13) ([#103](https://github.com/agenticcodingops/software-factory/issues/103)) ([182a7e5](https://github.com/agenticcodingops/software-factory/commit/182a7e572de5192e07bfa1da0f1765af9dcaa6a5))

## [0.6.0](https://github.com/agenticcodingops/software-factory/compare/v0.5.1...v0.6.0) (2026-12-14)


### Features

* **workflows:** ph-move with recipient pinning, destination authorization before cutover, and config-only drill targets (decision 7) ([#96](https://github.com/agenticcodingops/software-factory/issues/96)) ([5fb2f35](https://github.com/agenticcodingops/software-factory/commit/5fb2f356d7ff80aa4239e05274bde9fad1e54126))

## [0.5.1](https://github.com/agenticcodingops/software-factory/compare/v0.5.0...v0.5.1) (2026-12-14)


### Bug Fixes

* **bootstrap:** grant each probe caller job the called workflow's permission union ([#94](https://github.com/agenticcodingops/software-factory/issues/94)) ([46927c8](https://github.com/agenticcodingops/software-factory/commit/46927c80bd3af72588a8a6f33776e6f63c1ae5fb))

## [0.5.0](https://github.com/agenticcodingops/software-factory/compare/v0.4.0...v0.5.0) (2026-12-13)


### Features

* **workflows:** ph-vault-move and the bootstrap vault-move phases with a single vault selector ([#92](https://github.com/agenticcodingops/software-factory/issues/92)) ([e50afc3](https://github.com/agenticcodingops/software-factory/commit/e50afc3a010f6373e18ce89816714a82139f2c7f))

## [0.4.0](https://github.com/agenticcodingops/software-factory/compare/v0.3.0...v0.4.0) (2026-12-07)


### Features

* **workflows:** ph-restore rebuild and restore phases and ph-teardown park and destroy ([#89](https://github.com/agenticcodingops/software-factory/issues/89)) ([50d3324](https://github.com/agenticcodingops/software-factory/commit/50d3324e6e78d34ab3d508b7851fdedf4b965c46))

## [0.3.0](https://github.com/agenticcodingops/software-factory/compare/v0.2.0...v0.3.0) (2026-12-07)


### Features

* **workflows:** ph-deploy with recipient pinning and manifest handoff, per-target ph-rotate-age and ph-selftest, journal-compat release check ([#85](https://github.com/agenticcodingops/software-factory/issues/85)) ([b5ac457](https://github.com/agenticcodingops/software-factory/commit/b5ac457b5929b48a2bffdf6e596777b0cde812b2))

## [0.2.0](https://github.com/agenticcodingops/software-factory/compare/v0.1.0...v0.2.0) (2026-12-07)


### Features

* **bootstrap:** decision-2 code-owner carve-out, mechanical machine-user approval (sf-approve.py) and Actions approval settings ([#81](https://github.com/agenticcodingops/software-factory/issues/81)) ([32adc13](https://github.com/agenticcodingops/software-factory/commit/32adc134bf2ecb2c2af7f01e9288dd84d522ca2c))

## 0.1.0 (2026-12-06)


### Features

* **bootstrap:** manage the notes-gate and release-tag rulesets, rulesets receipt, gate-run claim ingestion, zizmor exception E2 ([#63](https://github.com/agenticcodingops/software-factory/issues/63)) ([87843b8](https://github.com/agenticcodingops/software-factory/commit/87843b8d1a46d3eda3654328706e19248f9136ef))
* **bootstrap:** operator bootstrap, OIDC probe and recovery helpers (WP5) ([#19](https://github.com/agenticcodingops/software-factory/issues/19)) ([dc7b201](https://github.com/agenticcodingops/software-factory/commit/dc7b2011ee7f3b1adb0469eafc5747c679c0a43f))
* **ci:** repository scaffold, CI, deny-list, release automation and ruleset payloads (WP1) ([#16](https://github.com/agenticcodingops/software-factory/issues/16)) ([7f52ef0](https://github.com/agenticcodingops/software-factory/commit/7f52ef07d96bfc46ac6a49dbf531da35e4801474))
* **gate:** instance merge gate (WP6 PR3) ([#53](https://github.com/agenticcodingops/software-factory/issues/53)) ([f51f2ca](https://github.com/agenticcodingops/software-factory/commit/f51f2cabd51fd80c19172488fc8ab0ca0e86afff))
* **host:** sf-host-agent and fail-closed cloud-init bootstrap ([#25](https://github.com/agenticcodingops/software-factory/issues/25)) ([0ff2be8](https://github.com/agenticcodingops/software-factory/commit/0ff2be8ee8f131ba7c5165623ff4ad2eb79cffef))
* **kit:** host upgrade, recovery and hardening (WP3) ([#17](https://github.com/agenticcodingops/software-factory/issues/17)) ([b224db8](https://github.com/agenticcodingops/software-factory/commit/b224db8038c47616b4067226d451d4bf00f3f357))
* **kit:** import the Paperclip and Hermes Compose kit ([#13](https://github.com/agenticcodingops/software-factory/issues/13)) ([ba1b42f](https://github.com/agenticcodingops/software-factory/commit/ba1b42fc4d583369f09d8b01829dd67ef816c8f1))
* **kit:** opt-in Claude subscription runs with credential refusal and an unbacked auth volume ([#60](https://github.com/agenticcodingops/software-factory/issues/60)) ([e0e9e6c](https://github.com/agenticcodingops/software-factory/commit/e0e9e6c00c97fefdfddfbbd2f73e6c9da9dd60c7))
* **ops:** ops plane workflows (WP6 PR7) ([#54](https://github.com/agenticcodingops/software-factory/issues/54)) ([ee7322f](https://github.com/agenticcodingops/software-factory/commit/ee7322f2a55db761b7db265ccfc9d992ffaa6d73))
* **renovate:** upgrade presets and release-notes gate (WP7) ([#20](https://github.com/agenticcodingops/software-factory/issues/20)) ([27def4e](https://github.com/agenticcodingops/software-factory/commit/27def4e21220b718e18c0b5cd407a9d43c684ed0))
* **terraform:** Azure modules, stacks and deployment guards (WP4) ([#18](https://github.com/agenticcodingops/software-factory/issues/18)) ([574d9d3](https://github.com/agenticcodingops/software-factory/commit/574d9d31d7111d76948b95955c63035b5a169976))
* **trust:** id-sf-mint, per-file federation and Tailscale allowlist, gate-aware probe and environment-aware federation ([#24](https://github.com/agenticcodingops/software-factory/issues/24)) ([2acf438](https://github.com/agenticcodingops/software-factory/commit/2acf4389924f9a4179f5e8e43cca0c92de25209b))
* **trust:** run-command rights for ops and restore on the drill resource group ([#30](https://github.com/agenticcodingops/software-factory/issues/30)) ([dcb7555](https://github.com/agenticcodingops/software-factory/commit/dcb75555169cb6bdd31428b27678b09c596dc9e6))
* **workflows:** ph-plan, ph-tailnet-import and ph-host-monitor with serialised, SHA-gated monitoring and head-content squat detection ([#64](https://github.com/agenticcodingops/software-factory/issues/64)) ([5425edf](https://github.com/agenticcodingops/software-factory/commit/5425edf787d0c508f2575563f03f285d7357c792))
* **workflows:** stdlib runtime, job-context self-checkout, per-workflow login table, recipient pinning, split workflow policy and lint exception E1 ([#31](https://github.com/agenticcodingops/software-factory/issues/31)) ([e7e4cc1](https://github.com/agenticcodingops/software-factory/commit/e7e4cc131f8daaa66c72e115a04b65c440298424))


### Bug Fixes

* **ci:** tighten Python coverage reporting ([#51](https://github.com/agenticcodingops/software-factory/issues/51)) ([0136a4d](https://github.com/agenticcodingops/software-factory/commit/0136a4d0d6d8acf99b7919dedfc1a7359647ea96))
