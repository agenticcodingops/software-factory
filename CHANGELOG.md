# Changelog

## [0.13.0](https://github.com/agenticcodingops/software-factory/compare/v0.12.0...v0.13.0) (2026-12-28)


### Features

* **ci:** add a line-scoped StrykerJS mutation adapter ([#336](https://github.com/agenticcodingops/software-factory/issues/336)) ([f2881be](https://github.com/agenticcodingops/software-factory/commit/f2881bea5c275ae4080f9240e510de708cf93dfa))
* **ci:** publish a gate result for each tested head ([#332](https://github.com/agenticcodingops/software-factory/issues/332)) ([b33f95b](https://github.com/agenticcodingops/software-factory/commit/b33f95b55e02cba7b5c136e4fb3f4bd8b0a7ec7f))
* **ci:** report when a rule for main or the release tags is off ([#323](https://github.com/agenticcodingops/software-factory/issues/323)) ([bf7cf63](https://github.com/agenticcodingops/software-factory/commit/bf7cf6382e00f249a3459bb43fd7733834b1f2ca))
* **ops:** repeat the port scan about once a week while the server is on ([#298](https://github.com/agenticcodingops/software-factory/issues/298)) ([5037355](https://github.com/agenticcodingops/software-factory/commit/50373551f73a4ac182f9f195db8ae748fdb9fefe))
* **templates:** add a consumer template with caller workflow, risk maps and ruleset ([#333](https://github.com/agenticcodingops/software-factory/issues/333)) ([728057f](https://github.com/agenticcodingops/software-factory/commit/728057fddaabb9af9ce20c97f5c329b11e73c223))
* **workflows:** verify a deployment and roll it back once when it fails ([#335](https://github.com/agenticcodingops/software-factory/issues/335)) ([d69524c](https://github.com/agenticcodingops/software-factory/commit/d69524c55e35bef5267f59a7dfdfd1584414906f))


### Bug Fixes

* **bootstrap:** let check count with override_cost ([#321](https://github.com/agenticcodingops/software-factory/issues/321)) ([a5f1093](https://github.com/agenticcodingops/software-factory/commit/a5f10932a9c00e068d25f8ed93b47eed807abe29)), closes [#318](https://github.com/agenticcodingops/software-factory/issues/318)
* **bootstrap:** name callers that init leaves at another release, and say why a cost or backup check failed ([#337](https://github.com/agenticcodingops/software-factory/issues/337)) ([54bcf2b](https://github.com/agenticcodingops/software-factory/commit/54bcf2b8f09cc63595dfc971625979b21744ced3))
* **bootstrap:** show why Azure refused the cost data, and ask again when it is busy ([#320](https://github.com/agenticcodingops/software-factory/issues/320)) ([624fcc1](https://github.com/agenticcodingops/software-factory/commit/624fcc1e43f86a1aaf79c6756f3414f9a2ea2dcc))
* **ci:** list removed defaults and decorators in the diff mutation gate ([#325](https://github.com/agenticcodingops/software-factory/issues/325)) ([ca913ca](https://github.com/agenticcodingops/software-factory/commit/ca913ca5968d1d89fcfd22232c7039a5d3b0636c)), closes [#262](https://github.com/agenticcodingops/software-factory/issues/262)
* **guard:** refuse weaker backup retention at a new Terraform address ([#327](https://github.com/agenticcodingops/software-factory/issues/327)) ([e3d9a7a](https://github.com/agenticcodingops/software-factory/commit/e3d9a7a8d92227cd7bfd9b7a3c5c48a4a27be3d7)), closes [#306](https://github.com/agenticcodingops/software-factory/issues/306)
* **kit:** fail a final backup when an application started again ([#308](https://github.com/agenticcodingops/software-factory/issues/308)) ([bda1554](https://github.com/agenticcodingops/software-factory/commit/bda1554ac4ac3a486786b0132ef8d83c0e4ca369))
* **restore:** check the source of a restored host early, and close the alert of a move's restore ([#328](https://github.com/agenticcodingops/software-factory/issues/328)) ([6604d1e](https://github.com/agenticcodingops/software-factory/commit/6604d1e24a91f4c821d2793ca8c744a7938189f9))
* **vault-move:** close six gaps in the fence, the switch and the barrier ([#331](https://github.com/agenticcodingops/software-factory/issues/331)) ([e7ede4e](https://github.com/agenticcodingops/software-factory/commit/e7ede4ebc525f8411a4f39725490603144b4c348))
* **workflows:** ask a busy cost API again ([#319](https://github.com/agenticcodingops/software-factory/issues/319)) ([0fd4775](https://github.com/agenticcodingops/software-factory/commit/0fd4775feb18b56d4fad876acea7e69b564a11a8))
* **workflows:** say why a check failed, and that a teardown left the server off ([#317](https://github.com/agenticcodingops/software-factory/issues/317)) ([4550ea4](https://github.com/agenticcodingops/software-factory/commit/4550ea4d88b87cf75bfc5f7f9fd79369471eb96b)), closes [#313](https://github.com/agenticcodingops/software-factory/issues/313)

## [0.12.0](https://github.com/agenticcodingops/software-factory/compare/v0.11.0...v0.12.0) (2026-12-27)


### Features

* **bootstrap:** add a read-only check before the setup ([#260](https://github.com/agenticcodingops/software-factory/issues/260)) ([e55b145](https://github.com/agenticcodingops/software-factory/commit/e55b1451570f50c5acc5dc8d5450cd808c5b2861))
* **bootstrap:** name an open carve-out pull request that must not be merged ([#294](https://github.com/agenticcodingops/software-factory/issues/294)) ([078352a](https://github.com/agenticcodingops/software-factory/commit/078352a93518222771ab1d71cdd5c5633fe51c47))
* **bootstrap:** write the settings that the bootstrap already knows ([#268](https://github.com/agenticcodingops/software-factory/issues/268)) ([998f204](https://github.com/agenticcodingops/software-factory/commit/998f20453058a88dc39e1dea496849432467c173))
* **ci:** add a diff-only mutation gate with a mutmut adapter ([#245](https://github.com/agenticcodingops/software-factory/issues/245)) ([ec42911](https://github.com/agenticcodingops/software-factory/commit/ec429116837a101c7e0cd2f961be1ad987d30ff9)), closes [#72](https://github.com/agenticcodingops/software-factory/issues/72)
* **ci:** add a red-green job for new tests ([#247](https://github.com/agenticcodingops/software-factory/issues/247)) ([d23eaa3](https://github.com/agenticcodingops/software-factory/commit/d23eaa34c3abec93a991a0295e358587e69dbaf7)), closes [#73](https://github.com/agenticcodingops/software-factory/issues/73)
* **ci:** add a test-count guard that any repository can use ([#258](https://github.com/agenticcodingops/software-factory/issues/258)) ([8820a34](https://github.com/agenticcodingops/software-factory/commit/8820a34c5b387c0e80e5ba85ec32b25d216c7b35))
* **ci:** let callers of sf-red-green fail what it did not judge, which is now green by default ([#297](https://github.com/agenticcodingops/software-factory/issues/297)) ([8d7396c](https://github.com/agenticcodingops/software-factory/commit/8d7396cd35062dd3b7d947fe078770e82df33cae)), closes [#263](https://github.com/agenticcodingops/software-factory/issues/263)
* **kit:** check a backup before a restore, and close an interrupted backup without its containers ([#267](https://github.com/agenticcodingops/software-factory/issues/267)) ([ccb5473](https://github.com/agenticcodingops/software-factory/commit/ccb5473a37387a102f77d8e5960268f28ab6bc25))
* **kit:** skip the nightly reboot while a host operation runs ([#251](https://github.com/agenticcodingops/software-factory/issues/251)) ([4c33f6c](https://github.com/agenticcodingops/software-factory/commit/4c33f6c735d9120b09e9d98c675985a74db0be03))
* **kit:** update Docker and Tailscale before work starts, and show when a restart waits ([#261](https://github.com/agenticcodingops/software-factory/issues/261)) ([a3670c4](https://github.com/agenticcodingops/software-factory/commit/a3670c4bffbcd769e0f3a5f494a6f262cde16d1b))
* **ops:** keep a fenced server off, also in old runs, and report it when it runs ([#273](https://github.com/agenticcodingops/software-factory/issues/273)) ([3acfc0f](https://github.com/agenticcodingops/software-factory/commit/3acfc0f812514001cec174c603b03480c7a624f1))
* **terraform:** let a server run without the budget webhook ([#265](https://github.com/agenticcodingops/software-factory/issues/265)) ([82eef2c](https://github.com/agenticcodingops/software-factory/commit/82eef2cd57abab6712fc97db653b7f4e8348a41e))


### Bug Fixes

* **ci:** close three gaps in the diff mutation gate ([#255](https://github.com/agenticcodingops/software-factory/issues/255)) ([#286](https://github.com/agenticcodingops/software-factory/issues/286)) ([bd9f39a](https://github.com/agenticcodingops/software-factory/commit/bd9f39a04b787ef5768002f4a4444a70663c6a9f))
* **deploy:** close the first gaps of the vault move, and say when it cannot work ([#287](https://github.com/agenticcodingops/software-factory/issues/287)) ([a07958a](https://github.com/agenticcodingops/software-factory/commit/a07958a8c3874cdb77e90ae984cc6a99502082dd))
* **deploy:** name the setting that is really wrong, and say what override_cost skipped ([#250](https://github.com/agenticcodingops/software-factory/issues/250)) ([cddd4da](https://github.com/agenticcodingops/software-factory/commit/cddd4daae8b1d8488020f1471c2921c140b1a977))
* **deploy:** read the ops callers on main during an upgrade and a rollback ([#271](https://github.com/agenticcodingops/software-factory/issues/271)) ([dcae4b8](https://github.com/agenticcodingops/software-factory/commit/dcae4b832534d1b6d8e51ed99da516e00b1a0ea7))
* **guard:** accept a known list or object in after_unknown ([#303](https://github.com/agenticcodingops/software-factory/issues/303)) ([4cdfe2a](https://github.com/agenticcodingops/software-factory/commit/4cdfe2aca1873efdbc2bac05b19e2b821716371c))
* **kit:** check that the applications are stopped before a stop backup counts ([#269](https://github.com/agenticcodingops/software-factory/issues/269)) ([591852c](https://github.com/agenticcodingops/software-factory/commit/591852cf0819ef49d2e5e7390944323eaf8b53d9))
* **kit:** replace the default Hermes model that OpenAI shut down ([#305](https://github.com/agenticcodingops/software-factory/issues/305)) ([eabc440](https://github.com/agenticcodingops/software-factory/commit/eabc44046f052b9fc65f65d0121d776ef9838754))
* **move:** tie a fence receipt to its run, and keep the proof before the device is deleted ([#295](https://github.com/agenticcodingops/software-factory/issues/295)) ([ea7d734](https://github.com/agenticcodingops/software-factory/commit/ea7d734ebc7493713587a8ac9dd7a66265c6f9a3))
* **ops:** close alert issues when their problem is over ([#266](https://github.com/agenticcodingops/software-factory/issues/266)) ([3b843f6](https://github.com/agenticcodingops/software-factory/commit/3b843f665bc1f998c4fe84da1f4f7c8c1b051712))
* **ops:** close alerts that stayed open, and stop three false ones ([#301](https://github.com/agenticcodingops/software-factory/issues/301)) ([8b66b4f](https://github.com/agenticcodingops/software-factory/commit/8b66b4f70e8cd75fb2354f3eff126ca9cf1efad5))
* **plan:** name the file and the setting that is wrong in ph-plan and the ph-move drill ([#256](https://github.com/agenticcodingops/software-factory/issues/256)) ([2c20209](https://github.com/agenticcodingops/software-factory/commit/2c20209331784f7872392b8253309c3584e47a3a))
* **selftest:** keep all results, and look for a protected parameter in test 1 ([#292](https://github.com/agenticcodingops/software-factory/issues/292)) ([8c7aa18](https://github.com/agenticcodingops/software-factory/commit/8c7aa18cddf278ee68c7ff3bf68aed900cb79063))
* **selftest:** make the self-tests prove what they say, with a guide ([#288](https://github.com/agenticcodingops/software-factory/issues/288)) ([2076075](https://github.com/agenticcodingops/software-factory/commit/2076075f61a9ec7f459e9e10e4a14df0d632ac71))
* **teardown:** finish a park that stopped after the VM was deleted ([dcae4b8](https://github.com/agenticcodingops/software-factory/commit/dcae4b832534d1b6d8e51ed99da516e00b1a0ea7))

## [0.11.0](https://github.com/agenticcodingops/software-factory/compare/v0.10.1...v0.11.0) (2026-12-26)


### Features

* **deploy:** change the VM size safely, and go back when Azure cannot provide it ([#223](https://github.com/agenticcodingops/software-factory/issues/223)) ([3e8eed9](https://github.com/agenticcodingops/software-factory/commit/3e8eed9a34db7d99ff44ec8dc4f1421917fe9b2c)), closes [#212](https://github.com/agenticcodingops/software-factory/issues/212)
* **hosting:** let a host run 24 hours a day with always_on ([#219](https://github.com/agenticcodingops/software-factory/issues/219)) ([da9e9a6](https://github.com/agenticcodingops/software-factory/commit/da9e9a6ac33f3aedf97c57d13c93a5a7a95c56b0))
* **kit:** let Hermes use OpenAI, Azure OpenAI or an Anthropic API key ([#241](https://github.com/agenticcodingops/software-factory/issues/241)) ([cf9258f](https://github.com/agenticcodingops/software-factory/commit/cf9258f55bddb005613671d83dcd21f2747b1992))
* **kit:** limit the memory of each application when both are installed ([#239](https://github.com/agenticcodingops/software-factory/issues/239)) ([0a5dbf2](https://github.com/agenticcodingops/software-factory/commit/0a5dbf2f7708863305cb10ed87b5744d1aefe3ff)), closes [#213](https://github.com/agenticcodingops/software-factory/issues/213)
* **ops:** open an alert when Linux stops processes for memory ([#240](https://github.com/agenticcodingops/software-factory/issues/240)) ([eb9fa08](https://github.com/agenticcodingops/software-factory/commit/eb9fa0838e5a3894dc71c9716a9f1f996abaad3f)), closes [#213](https://github.com/agenticcodingops/software-factory/issues/213)


### Bug Fixes

* **ops:** a backup that was cut off no longer blocks the stop ([#224](https://github.com/agenticcodingops/software-factory/issues/224)) ([11d7ce2](https://github.com/agenticcodingops/software-factory/commit/11d7ce2251152efb53d291555b0e474cf3abdbf3)), closes [#221](https://github.com/agenticcodingops/software-factory/issues/221)
* **plan:** warn about the cost of a size with the rule that stops the host ([#242](https://github.com/agenticcodingops/software-factory/issues/242)) ([2531d49](https://github.com/agenticcodingops/software-factory/commit/2531d498c02eec0002f7ce6e5ca3dcc078def14c))

## [0.10.1](https://github.com/agenticcodingops/software-factory/compare/v0.10.0...v0.10.1) (2026-12-25)


### Bug Fixes

* **release:** run the kit tests from the archive in CI, and fix the test that failed only there ([#214](https://github.com/agenticcodingops/software-factory/issues/214)) ([010592d](https://github.com/agenticcodingops/software-factory/commit/010592db4c9d7f83a536bce01839859149e90536))

## [0.10.0](https://github.com/agenticcodingops/software-factory/compare/v0.9.0...v0.10.0) (2026-12-25)


### Features

* **bootstrap:** let a person who works alone opt in to merging their own instance pull requests ([#163](https://github.com/agenticcodingops/software-factory/issues/163)) ([0947cdd](https://github.com/agenticcodingops/software-factory/commit/0947cdd2100ff94c20dd7d2d9e0bfceef30ff875))
* **bootstrap:** manage and check the Actions policy the release-notes gate needs ([#153](https://github.com/agenticcodingops/software-factory/issues/153)) ([4b12c03](https://github.com/agenticcodingops/software-factory/commit/4b12c03d03ff5ceccca3233a921eb52026a04e89))
* **bootstrap:** store the backup key in a passphrase file, and offer a way out of a failed attempt ([#193](https://github.com/agenticcodingops/software-factory/issues/193)) ([9bcedbc](https://github.com/agenticcodingops/software-factory/commit/9bcedbc7b4fd0cd6b151180aa75130f08634ef5b))
* **ci:** add a risk map with its checker, and the reusable fail-closed check sf-required ([#180](https://github.com/agenticcodingops/software-factory/issues/180)) ([512e652](https://github.com/agenticcodingops/software-factory/commit/512e652ad285005ebfbbaea00bdd0b1ababf546f))
* **deploy:** complete a first install in two runs, with a planned stop for the secrets ([#158](https://github.com/agenticcodingops/software-factory/issues/158)) ([90d5e5c](https://github.com/agenticcodingops/software-factory/commit/90d5e5ce130deb48299017db5fa0430d5959d6aa))
* **host:** fetch the kit from the configured repository, and refuse two sf-data disks ([#173](https://github.com/agenticcodingops/software-factory/issues/173)) ([82eff0a](https://github.com/agenticcodingops/software-factory/commit/82eff0a0d5bf5a49341bb861cb89df7cdce887f6))
* **instance:** add AGENTS.md and JSON Schemas for the configuration files ([#166](https://github.com/agenticcodingops/software-factory/issues/166)) ([8ba6994](https://github.com/agenticcodingops/software-factory/commit/8ba69944f37ebb632e0ad06239a654082e840c9a))
* **kit:** prune older rollback points after a completed upgrade ([#151](https://github.com/agenticcodingops/software-factory/issues/151)) ([45b979a](https://github.com/agenticcodingops/software-factory/commit/45b979a676c13281393587578dcb158f9f7c151d))
* **restore:** prepare a rebuilt host with a kept data disk, and finish the offline restore protocol ([#181](https://github.com/agenticcodingops/software-factory/issues/181)) ([8ffa080](https://github.com/agenticcodingops/software-factory/commit/8ffa080754e52a953ad6e01aa32f5fa22edd431b))
* **restore:** run a restored system from the installed kit, and clean up an interrupted restore ([#155](https://github.com/agenticcodingops/software-factory/issues/155)) ([ad81ea0](https://github.com/agenticcodingops/software-factory/commit/ad81ea0931ecc3fc97dee421c833fbd770cfb16a))
* **teardown:** remove a first install that joined the tailnet but never finished ([#164](https://github.com/agenticcodingops/software-factory/issues/164)) ([3783c89](https://github.com/agenticcodingops/software-factory/commit/3783c89535739d16bc01659c96ba667cc1ad3071))


### Bug Fixes

* **bootstrap:** keep clearance writes safe and allow gate-clear without a machine user in operator-only mode ([#171](https://github.com/agenticcodingops/software-factory/issues/171)) ([5eca04a](https://github.com/agenticcodingops/software-factory/commit/5eca04aa43da088c54de486992ad8688ca3bdd95))
* **bootstrap:** make a classic age key when age 1.4 makes post-quantum keys by default ([#176](https://github.com/agenticcodingops/software-factory/issues/176)) ([d4225d0](https://github.com/agenticcodingops/software-factory/commit/d4225d02b85f6eed291b7abf4093d629f42b902b))
* **bootstrap:** match the real Azure CLI and service in trust, vault moves and restores ([#207](https://github.com/agenticcodingops/software-factory/issues/207)) ([0208cfe](https://github.com/agenticcodingops/software-factory/commit/0208cfec4e5c192b8abcd9f29d51729063d06563))
* **deploy:** let a stranger install, and retry or remove an install that Azure refused halfway ([#149](https://github.com/agenticcodingops/software-factory/issues/149)) ([a20c611](https://github.com/agenticcodingops/software-factory/commit/a20c611ce36c87d021ae8b9a7b997f63a4055f72))
* **deploy:** make interrupted rollbacks, upgrades and stops recoverable ([#191](https://github.com/agenticcodingops/software-factory/issues/191)) ([2f21df8](https://github.com/agenticcodingops/software-factory/commit/2f21df837a99ae97246ad75aa1fdf5fcca4db1d3))
* **deploy:** name a missing or unusable shutdown setting instead of a near shutdown ([#172](https://github.com/agenticcodingops/software-factory/issues/172)) ([7dbaf3c](https://github.com/agenticcodingops/software-factory/commit/7dbaf3cbdf7972ff92ca9cac670f48ab479ab5db))
* **gate:** decide without OIDC, accept only real workflow pins and latch on a movable rule ([#156](https://github.com/agenticcodingops/software-factory/issues/156)) ([1b06e47](https://github.com/agenticcodingops/software-factory/commit/1b06e474b86538d0a5c31298a76f920710570f06))
* **host:** read the VM and its custom data where the pinned modules keep them ([#195](https://github.com/agenticcodingops/software-factory/issues/195)) ([a3446b4](https://github.com/agenticcodingops/software-factory/commit/a3446b434b81d8b5e8ccb940a95aea8c4a7522d2))
* **host:** renew the expiry date on every approved deployment ([#192](https://github.com/agenticcodingops/software-factory/issues/192)) ([943e13d](https://github.com/agenticcodingops/software-factory/commit/943e13da101a3e29a820f76336e42048148b282c))
* **host:** use the activated kit path, make the kit scripts executable and create the admin account ([#152](https://github.com/agenticcodingops/software-factory/issues/152)) ([daf2e73](https://github.com/agenticcodingops/software-factory/commit/daf2e735ebb274cd528b7dd50b83f189016fc3ce))
* **install:** keep the first install working when Ubuntu, Debian or Tailscale behave as they really do ([#197](https://github.com/agenticcodingops/software-factory/issues/197)) ([67f4e84](https://github.com/agenticcodingops/software-factory/commit/67f4e84b779289bc0c4753da10584fa52ea0d453))
* **install:** stop false alerts during a first install and close the merge gate alert ([#190](https://github.com/agenticcodingops/software-factory/issues/190)) ([6cb0278](https://github.com/agenticcodingops/software-factory/commit/6cb02786659158b18d46b52a5570f26beb1aa708))
* **kit:** move Paperclip to v2026.1214.0 and renew vulnerability exceptions ([#143](https://github.com/agenticcodingops/software-factory/issues/143)) ([f5f0c80](https://github.com/agenticcodingops/software-factory/commit/f5f0c80c062b9abc9b4522d0b3092b2c22efc6e0))
* **kit:** prove that the writers stopped before a backup or rollback point reads data ([#170](https://github.com/agenticcodingops/software-factory/issues/170)) ([485f7c9](https://github.com/agenticcodingops/software-factory/commit/485f7c93724f9cf7059d2c16f9720102c63d08a1))
* **monitor:** stop a host on time when its start failed or was re-run ([#157](https://github.com/agenticcodingops/software-factory/issues/157)) ([b4161f3](https://github.com/agenticcodingops/software-factory/commit/b4161f3a81c8576f9237a2fc56a9b60dd935c951))
* **ops:** finish a stop when a deallocation, a read or a receipt fails ([#165](https://github.com/agenticcodingops/software-factory/issues/165)) ([b1da2fd](https://github.com/agenticcodingops/software-factory/commit/b1da2fd91789afdf992590e11bbe132f2f71ce7a))
* **ops:** give the key change and the self-test two hours, and complete four notes in the guides ([#205](https://github.com/agenticcodingops/software-factory/issues/205)) ([0dca4c7](https://github.com/agenticcodingops/software-factory/commit/0dca4c797a549d5e2b32e201a4041e227cb59745))
* **ops:** keep the daily stop reliable and start the apps again after it ([#150](https://github.com/agenticcodingops/software-factory/issues/150)) ([16e48a6](https://github.com/agenticcodingops/software-factory/commit/16e48a65d78be8afca0f79e6c6c1cd32f2b6cdc1))
* **ops:** make the first deployment work in every region and explain every stop, alert and upgrade ([#209](https://github.com/agenticcodingops/software-factory/issues/209)) ([97f5948](https://github.com/agenticcodingops/software-factory/commit/97f5948aa8c6df167a640895e8f18d503c06d589))
* **ops:** stop the host for a high cost forecast while a park cannot be undone ([#189](https://github.com/agenticcodingops/software-factory/issues/189)) ([ab73712](https://github.com/agenticcodingops/software-factory/commit/ab73712f412aed700251f958fca4919f2c853241))
* **tailnet:** make the GitHub and Tailscale bootstrap work with the real services ([#206](https://github.com/agenticcodingops/software-factory/issues/206)) ([0820b67](https://github.com/agenticcodingops/software-factory/commit/0820b677eeeb1114618f73ac1343a59629b1c727))
* **tailnet:** refuse an SSH check period longer than 12 hours and document the period ([#184](https://github.com/agenticcodingops/software-factory/issues/184)) ([e98e7ce](https://github.com/agenticcodingops/software-factory/commit/e98e7ce34e57c42ca45e748a2dffb2314f386ba2))
* **teardown:** recover a lost park receipt, bind the tailnet device to its target and add a read-only probe ([#182](https://github.com/agenticcodingops/software-factory/issues/182)) ([da28d49](https://github.com/agenticcodingops/software-factory/commit/da28d4940d27f3d5fa08859f3a588aad26735698))
* **tools:** match how the Azure CLI, Run Command and Cost Management really behave ([#204](https://github.com/agenticcodingops/software-factory/issues/204)) ([32ab658](https://github.com/agenticcodingops/software-factory/commit/32ab6581825aded0e42bff08eb35790ec1d0d463))
* **trust:** derive federated-credential keys from the environment, not from list order ([#160](https://github.com/agenticcodingops/software-factory/issues/160)) ([e76ea36](https://github.com/agenticcodingops/software-factory/commit/e76ea36613385599db92c18b6f3595944c8f91fa))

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
