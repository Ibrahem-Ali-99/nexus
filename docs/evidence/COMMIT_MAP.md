# Commit identifier map (2026-12-09)

Before publication, commit author and committer e-mail addresses were rewritten to the owner's
GitHub noreply address. Only that metadata changed: every tree, and therefore every file and
artefact, is identical, but each commit identifier changed. Benchmark artefacts and protocols
record the *original* identifiers (`git_sha`, run-directory suffixes such as `-a6f77ec3`); this
table maps each original identifier to the published one. Verify a row with
`git rev-parse <new>^{tree}`, which equals the original commit's tree.

| Original | Published | Subject |
|---|---|---|
| `07d1fdc2b8653b1a4746ba6a0fe2c27a015bfe73` | `3f58a7ba86525adf8b4a244f52e3c03e4527fb72` | Record the M7 example experiments and document ADR-024, outcomes and limitations (EV-4, RT-5) |
| `0c2633689a6229f61cb436a1d4cee33acd725668` | `fd1bc72cb36b1ac8c4ac3e3ef3f12ab89dbef4da` | Add the console frontend specification and design system |
| `0d998bde5d1f03f78f52cf67387532cd8a033b74` | `29c860e00768f829f13cc1ce86257ce5ff148dc8` | Refresh the console screenshot gallery after the final review fixes |
| `0fffbb53829604a793638d13fe96cacf2703d775` | `f14b621cbdd2ba651c794df5e98b9a6c2c7ba538` | M2: cluster-level splits, provenance manifest and pre-registration |
| `124ceeb0dc59046d787a3dcc634256cdb5924f46` | `81e5b14ff22a10e1e2696c3fc19aa92a4ab77e01` | Containerise the platform: gateway and console images, Compose overlay and HTTPS proxy |
| `12e8f10e879b7425a80b206ac674d50c14456e9c` | `c33d662e4cd5e64f8e5d239a2b9df7737eec41a6` | Write versioned JSONL datasets with LF line endings so the pinned hash survives checkout (EV-1) |
| `17065eea4dfb6c6ed92667b172c113ba9ea556c8` | `87b341a03f8cefb2c238ca59e1ec72d1a8de3c68` | Document the release: README, deployment, operations, case study and demo |
| `1b8481ed4741ede5ca98e2af47ba595c584dd33f` | `51b5853bd1fb32507bfa6acf274b46c7f5675b47` | Patch container images after the Trivy scan |
| `23be9d21b090d925d46b33a29a2b1e25a4d561c2` | `8fcd19bacbe8f86a5a5c56b0a3f9c228b7c40c5e` | License the project under the Apache License 2.0 |
| `2767922fab6e20c1591a7a2f774c0dd9f9505291` | `f8b2deedc65d29a338439dcd29c4050b8622b08a` | M1 hardening: record the mock stall investigation and keep a minimal reproduction (NF-3) |
| `28f423363bf69e8caffd671950253d43495769fb` | `5f0e636f71b62da65fe5d0d613cde32149efc708` | Prepare the repository for publication review |
| `2ad0889464cf8a06cd292b71b9b7debdceda5131` | `9c0a050dc73087e18734e45a5ad223f055ea0070` | M6 docs: ADR-023 review outcomes, SECURITY authorisation matrix, roadmap M4 hardening and M6 outcomes, phase update (AC-6) |
| `2b5ceed6cb6fc0393662af44c0d5790ca6a9180a` | `3227e9432a689e1d880da81de1ed303d839bea37` | Build the console modules, the streaming playground and the e2e suite |
| `2bbdafa4cc381a72d436ceb476861af291e71216` | `232923f1d639abba676832ea86c6ea138c5df93c` | M1: enforce per-package coverage and required integration in the gate; record M1 outcome |
| `312225144dbf70731d1ec96a3c490f0da83bb934` | `19f461b90a1ac9c5eab9ef1d28ab5ef07c5ff376` | M2: write run artefacts with LF line endings on every platform |
| `343dc31b2fe8dfb6630107c8497250e0ea80ecb8` | `c3d057fdef3a38878282961e9a193d8d294814a8` | M0: project foundation |
| `37ad2d776a31f53f62106381f5784fd8bce04f1c` | `97a9b31732c17d38971015a4c65d7600d280074b` | Capture the redesigned console from the production containers |
| `38d0df95ed03d02cf582ccd716ef865baabfd63f` | `7131336acf1d7c5bbcfdc2258dc4409f3d297f9e` | M4 verification: settle, release and close a stream whose relay never started; m4 overhead protocol and harness suite (AC-3, NF-1, EV-7) |
| `39339dc65d30d128a732b952e26a6237836fc053` | `6f5f05483d6eabb1576b20f314ac437a7c78c521` | Bound endpoint-executor spend under concurrency with reserve-then-settle (EV-1) |
| `3b3b9deea5af00d25a92e2f87e893c08126eda33` | `ff63c78bdff8d791646e9ce475679ec40ffbef7b` | M1 hardening: pre-register streaming before/after protocol; record failure context in the harness |
| `43bd2483b590026b18bc866b7a0dc70568aea52f` | `3c8394218bb86ab4950a57e5859bf5fdf77bd91b` | M6: multi-tenant governance with RBAC, a narrow admin role and an audited control plane (AC-1, AC-5, AC-6, TN-2, TN-6, TN-8) |
| `4430d8e88ffce14f63031aec03f7c5c7f20cfa37` | `fdf9531d060007168231c8a174f237cd544cc8d2` | Docs: report M2b MEASURED results (G1 FAIL), resolve U-07, update roadmap and commands |
| `4ba23935e22acc1dc43051d2b362815f32d9a8d9` | `c8dbe3ea80551af712d287ae9c54931b58d01a3f` | M4: exclude the evidence directory from the fault-injection dirty-tree check (AC-4) |
| `4bc8f55654474c12cfc69070dac3e49403f79d98` | `a28dfde1de2b77173ae539c08359b0ca0fdcbc80` | M4: rate limits, atomic budget reservations, retries, fallback and circuit breakers (RL-1..RL-6) |
| `4ca558bbbfb15eec9ac9809245e2160ed0a0eab8` | `a7d5530bb11680b95bdd2074afac439a9472b702` | M3a: deterministic constraint routing with versioned routes and auditable decisions (RT-1, RT-3, RT-4) |
| `5019d904768271ecd2bd83da4dd96f469ec5e47f` | `4cfcc01d3a41099e49d8bddbc814c6a445f6600c` | Make the demo seed's gated route steps resumable |
| `505c9e568515e1c251a029f033be2ba859ed45ba` | `aeb64ec5917c79440b24f3c6c1274dcb708735bb` | M1 hardening: record streaming benchmark Deviation 1 (aborted contaminated baseline run) |
| `517b216fafc469f5ec27fb67fb1edfb4d5c15159` | `0b23c924975efafadfc19c270a19c90e5afc95a2` | M2: kNN router, Learn-then-Test certification, baselines and E2/E4 runner |
| `52af672e302280b3f42d747e67db6e9844e9a23c` | `b96f2a7ac3bbcf06b80a4a3bd8174fe1e0c9860b` | M1 hardening: IPv6 SSRF reach policy, upstream size limits, streaming spans, batched relay, partition retention |
| `59d8dfdb8f69ac7d81c0d51c7b214b8d5fe4b08e` | `b1eb11cc2b14c5eccaed884e78896cfac939b382` | Record the local backup and restore drill evidence (OP-2) |
| `6572349ef15fbb1a793673ec3354410b635ead37` | `138c8ea9e4cd3a8641982919514db8fef60e2897` | Add CI jobs for the console, the images and full-stack end-to-end tests |
| `67ae964c39880abef9400c4de28b1e7137fafaea` | `54ff8dbdf9b9a8e126487aad80b32669d0dd2031` | M2b: pre-register second G1 suite and routing-validation experiments |
| `68de1651fe5db763c651440a01950a00434797cf` | `0700676a8a4450076f8b39d92a8f51c816ed28ca` | M1 hardening: record the streaming before/after benchmark result (NF-1, NF-3) |
| `6acc25356be180eaae6ef8a62433860b97d5b739` | `b8f2de97beae5469a80a81422e87494837a3b5d5` | Document ADR-025 to ADR-027, the shadow-lease addendum and the backend security notes |
| `726f27cc9563cac9ba0391c9ad14dbb74254a569` | `144edde4e92f2700024c53c1d1b0a518eddf2624` | M1: add acceptance check A2 script (OpenAI SDK via gateway to local Ollama) |
| `733f247f73a83e2e22b196ad89963ba16c2c0da1` | `af19018786a77814bc51394b480983472b0fee31` | Add the console scaffold and vertical slice, and the demo environment seed |
| `79f593e2951509a1a1a1a9d75655933afd4da504` | `2ccbd5343f75aeac26be4c913113924db980cac9` | M2: pinned LLMRouterBench loader and local ONNX embedder |
| `7bd2b6d75b78d59bc96f4cd2c87a48ce6544baac` | `4c5674ab0ed3cef2e7728ef95a906e42adeee096` | Serve IP clients without SNI and run the demo seed from the mounted source |
| `7df083c91ec507d891db59c588fd87d426f641ed` | `505c2089d8b1ee4b536b43f50f858386e12a564e` | M4 hardening: cut the budget reservation to one statement and skip it for unbudgeted tenants (NF-1, AC-3) |
| `7fe55f97c53e8bd362bee3df3c6179f6cfd27c42` | `7def031ba90f8e5e9214419dc903ed3185f0168d` | M7: evaluation experiments, regression gate and shadow routing policies (EV-1, EV-2, EV-4, RT-4, RT-5) |
| `811a712670626226e11de689cd69ec8d44f8bd22` | `90d9688d1d15bdc544b7e89bcacde788c960c32c` | Document the M6 follow-up: control-epoch addendum, restore drill evidence and operational limitations (AC-1, OP-2) |
| `8543c16bc3ba6de2b7366bd634fae64e89e83ff5` | `f26b3b84fbb9d30378435be86571c6932e88bebd` | Run the namespace holder on the pinned base image, not the gateway image |
| `86976be5ccaa79284d1151f8e7fd9c5f9252905b` | `216650f42df4da5fdc504a44393603b3f947bdc7` | M1: resolve review findings in ledger, relay, egress inputs and schema |
| `8840cb3bca128884aea9eac97a80186fc23a1ecd` | `2f921c51bc4c8c2a606a5311cecf33c83ff842f7` | Add the encrypted, tenant-scoped exact response cache (CA-1) |
| `8e586dec9c91da5706b4eec004e92d139327a5bc` | `81e937dbe15117264950f64efa764c38781012e1` | M2: record exploratory as_recorded cost-policy sensitivity run |
| `9155adaccca2e59c2e0f6db5b0178abed704ec92` | `03789ba155fe3175541c841fbcd7e0c184280ebe` | M6 follow-up: Postgres control epoch as invalidation backstop, M4 regression tests, backup/restore drill (AC-1, RL-4, AC-2, OP-2) |
| `93147f9b3c0af42f56e5b7b33b1a9cb21bb51b48` | `9ca79a2da157407b849a7adbb66d859e0fe958d5` | Let the endpoint executor evaluate route arms (EV-4, ADR-025) |
| `9351ed175907213c95a64034c69391763184066c` | `dd763d8617a85f60377cd217e1fa040c40dca238` | Add NEXUS planning baseline (v2 after independent review) |
| `9d3534ee8f7996b4a36def6e2426da841a3925f9` | `7267ba270f1b8c3c0100d4846e97e54195b34100` | M4 hardening: per-deployment capacity, strict limit mode, reservation retention and overrun accounting (AC-2, AC-3, RL-6) |
| `9dea52753081d0ac7a58d3ba14a49a8b152d1b67` | `db0d54c6465e9f6567b945f873df18be0c47a952` | M1 hardening: make the benchmark harness fail safe; record Deviation 2 (NF-1, NF-3) |
| `9fb5773374e13f769c9f2351c5762bd62c9d9257` | `423a809c27e97ff456c54ae7577dcd1c6f0bd90f` | Restore SECURITY.md and add the M7 security notes; README and project phase for M7 (ADR-024) |
| `a4a65d5ff0e1a26e24de41580bd7beabe2d2c901` | `4b128ef2d21add4153939f45528cc4abb6d98bf2` | M4: correct the degraded-mode rounding note (RL-6) |
| `a6f77ec35aee1889a578c2e31b59f12a8314055f` | `f0c3032588d24957ea90b8b5b74c1c572fba7434` | M2b: record each suite's fit summary (reference, hull vertices, kNN config) in results |
| `acb9502dec3db2085a45e90e4449fdaf8b770598` | `e2fb459a0fd3a6b89ec05fb1a325dc1a6fd32de5` | M4 hardening: record the pre-registered m4 overhead runs before and after the reservation fix (NF-1, EV-7) |
| `ae5b665f5ddad7da99114dd393eed5df76a2f770` | `fcf029f8ee946d21f907ff84fe84717b59ca8442` | M2b: committed run (G1 primary FAIL; suite 2 not supported) |
| `b1331187718b3b86f198cce92069664da3c96aec` | `0dc22883e39b5249e5f5bca47e4c11cdc4d6ad6b` | Apply review findings to the executor, cache and console; document the console |
| `b1f84cdd3c575c1d5d5637881baf16eb5a13a8e7` | `6c4f6ce702f1c82363d589b9341a2c58a03980b6` | Add read-only model registry and rate-limit views to the admin API for the console |
| `b2e306be9fc1f3f1a5f348891d1b07170af641e2` | `0223aaf9064989ab829b400bc96978d625f6e561` | M1: commit overhead benchmark run and A2 acceptance log (EV-7, NF-1, NF-3) |
| `b4528224553f9ecec628bdb5e53f5cdc29ba8c1c` | `b2ec34f65e32a5473218d16bf024debef20fc150` | Enforce the shadow decision cap strictly across replicas with leases (RT-5) |
| `b4b58a782edfaac18c750f781b7a967ae3e17787` | `6aa43dd51dc0d68b044222ca1e504df350a538d7` | Fix WCAG 2.2 findings from the release accessibility review |
| `b528b6b0db69e8637e431f0dfa2b46ae6cc5d4da` | `9ac7e0db8097f3cb7d74890fe5f00c4920e359f2` | M1: record benchmark harness deviation before the reportable run (NF-1, NF-3) |
| `b53addf09f9d3d3851b2f43d848232b74dc20a11` | `0a351f6d30b219ec88068e8ee61737429bd3629a` | Ship Grafana dashboards as code and scrape the gateway (OB-2) |
| `bbe832f6a6cb314e000288be0613f2b839a4f820` | `898a859c43a7c8bbe78e8463e8024c68dabd37f9` | Add Anthropic Messages and Gemini generateContent adapters (PV-1) |
| `bef7f3054224614ccebd0e246460c82963d703cf` | `89db3d2f72bef79257490874f9a73ae58e6ad470` | M1: pre-register overhead benchmark protocol and acceptance checks (EV-7, NF-1, NF-3) |
| `c077783fee5033e289106cc9d1fabb8179e52e17` | `8b4d5f70f2ef7f6db070a08594b4f97e75dbd964` | Docs: report M2 MEASURED results and sync status, decisions and commands |
| `c33d0f63df8f93bebcb62040c15ff5aaf58f88b9` | `beedf3b2b331fe07d362b2e110a1d04993647924` | Add black-box adversarial probes and their results against the release stack |
| `c41fb17c8e0451a05cab2e1292f4e65c00387d17` | `f0557ba1a4376d48044b70498b8f08205b3696f5` | Resolve v2 verification findings and add NotDiamond/Martian research |
| `c7aa67cad5b0502330fe7ecf2a4189c970e309bc` | `d038cf8d455ee64ef4465606c7341e0401395e76` | List a tenant's routes in the admin API for the console (route.read) |
| `c9d1b9263637527b1ed5c73cfb0ec39178a05a3c` | `1e09333985a659d7cf1eab52be7877b57a5fd940` | Gate route activation on registered evaluation evidence bound to the exact version (EV-4, RT-4) |
| `cd196175249b7f5d7c1c6b2993e2e9a4b3454ae5` | `1b4972f86e66f38e9c2297f2edb5a441974a6485` | Docs: apply M2b fact-check corrections and evidence-status labels |
| `ce57f9075b247f1d912eab659dec244b0aca6c49` | `83726072eba0ebfa24dbfd1372e2e36d197bb145` | M2: resolve pre-run review findings; record protocol deviations |
| `d0a24e66b9e10b199c670d9ad68c09852ac4adac` | `2d484c7f8fcbe1232a94b2b7fe6ae13198bdc0f7` | Generate a labelled synthetic traffic history for the demo tenant |
| `d32e2764ae7980b909415f5b526e22d6216fc272` | `b95540a509fc72fe12ee3f47f6a5194cce6c0eff` | M2: record pre-registered E2/E4 run on LLMRouterBench (impute_median) |
| `d9ebd84d38994acc84713bfc9f1da651f5a3a60b` | `4ee5f33a71bc95ef2c2f22c539535879e47eeab6` | Apply final review findings to the proxy, seed, console and docs |
| `dd36f39b0306e0498e351748d3e47da254586b86` | `44e4a62732f4c09dcb50802e5c66c13406553610` | Redesign the console: identity, instant themes, dashboard and signature pages |
| `e14f19e58cd8cad5c2e17638778b05fce4479d69` | `71aede1ff3afafefa90b7bcfba494c8bac11fcd5` | Report p50 and p95 latency of successful requests in usage reports |
| `e1fccf5891a6d3eede1fab8420c906dd182cefaf` | `118ca9a374d40762a7a40642febfe1ff3b051000` | M4: record MEASURED fault-injection evidence, deferrals and limitations (AC-3, AC-4, RL-6) |
| `e263bea7ee43d79de06ad5a5b3032a733688f805` | `53d6f1d9429a494174541787ada6c4da50b3cf88` | Restart the shared-namespace services whenever Compose recreates the pod |
| `e270084ee36e5f6e556b3bbd81e08068efcba177` | `6026387b4431d518a9b409b5b9108cd908d82755` | Polish the console after a full visual review and tighten release security |
| `e63cebefe616c65be3db403b8ec1a348dfffd8a0` | `38479801028226c51a925e01a9f1f79cdfb20655` | Hold the shared network namespace in a pause container |
| `e6c120cb2fc4c9b2701d50d1ad852ff287af90b1` | `e4aea0ee7758a8ed7f5107a5731833cc4863bf56` | Price endpoint replies by the gateway's served alias (x-nexus-model) |
| `f3f3f6988f03ec0e7e36624c35d75856eb08a2f4` | `51d5ebb07e8f6feb79a06fc0a192fbe21f5e4ec4` | M2b: apply independent statistical and implementation review fixes before the committed run |
| `f73364d00023aec3d2dba517da4a50520ffa6ba2` | `dbb1a14de1a2f8111e95e5da4469b17fb4146153` | Bound the demo seed's concurrency and compare normalised route definitions |
| `f74c6877cd9cf6f64ea6aa37c91378466baaf0d4` | `7051b0ff23eba1a10e13861aa627805ec1a5b993` | M2b: implement second-suite loader, floors, rule router, cost study, sensitivity, HLE diagnosis |
| `fdd76708cf72cc84f2f6deaba18a419e9504b0cd` | `517bd79fe88643915622fb8d0e3735933ea2cce7` | M1: gateway vertical slice with tenancy foundations |
