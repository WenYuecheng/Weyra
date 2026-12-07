# Third-party notices

## Adapted agent interfaces

Portions of the loop, host assembly and Hook interfaces are distributed under
the following third-party MIT copyright and license notice.

MIT License

Copyright (c) 2026 zxj

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.


## Microsoft SkillOpt (`skillopt` & `skillopt_sleep`)

The modules under `weyra/skillopt_vendor/` are ported from Microsoft SkillOpt,
commit `dc0b5e654cafa1073a2819086151c1e0d13012f0`:
- `skillopt/types.py`, `skillopt/optimizer/skill.py`,
  `skillopt/optimizer/scheduler.py`, `skillopt/evaluation/gate.py`
- `skillopt_sleep/types.py`, `skillopt_sleep/memory.py`
Source: https://github.com/microsoft/SkillOpt/tree/dc0b5e654cafa1073a2819086151c1e0d13012f0

MIT License

Copyright (c) 2026 Microsoft Corporation

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.


## SkillDiff (`How-Self-Evolution-Reshapes-Skills`)

The modules under `weyra/skilldiff_vendor/` are ported from
`LitaoGuo/How-Self-Evolution-Reshapes-Skills`,
commit `db2cdbde29e752ebc9cc81817f17400b64056c40`:
- `experiments/items.py`, `experiments/skilldiff.py`
- Draft-only prompts, judgment parsing and prior coverage in
  `experiments/generate.py`, `experiments/judge.py`, and `experiments/model.py`,
  adapted in `weyra/skilldiff_vendor/prior.py`
Source: https://github.com/LitaoGuo/How-Self-Evolution-Reshapes-Skills/tree/db2cdbde29e752ebc9cc81817f17400b64056c40

MIT License

Copyright (c) 2026 Litao Guo

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.


## DeepSeek Harness checkpoint prompts

The constants `COMPACTION_INSTRUCTION` and `CHECKPOINT_PREAMBLE` in
`weyra/core/compaction_prompt.py` retain checkpoint prompt text from
DeepSeek Harness, commit d743267388641bc76f17c45ce8b4c231aed1d32c,
`packages/compaction/compaction-basic/src/summarizer.ts`.
Source: https://github.com/deepseek-ai/deepseek-harness/tree/d743267388641bc76f17c45ce8b4c231aed1d32c

MIT License

Copyright (c) 2026 DeepSeek

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.


## Alibaba `skill-up` (Observer Source and Evaluation Interfaces)

Weyra uses the following parts of `alibaba/skill-up` at commit
`4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f`:

| Upstream source | Weyra usage |
| --- | --- |
| `plugins/codex-skill-up/scripts/observer.py` | `REDACTION_RULES`, `redact()` and `assign_observation_id()` are copied in `weyra/_skill_up_observer.py`. Weyra retains additional credential patterns. |
| `observer.py`, `candidate_case()` | The case ID, description and prompt generation are adapted in `candidate_case_fields()` for an observation from Weyra's Session and a JSON draft. Weyra's own `ReplayCapture`, draft storage, approval locks and manifest registration supply inputs and maintain the approval record. |
| `internal/judge/agent_judge.go` | The named Boolean criterion protocol is adapted to Weyra's order-swapped pairwise judge in `weyra/skill_judge.py`. |
| `examples/code-stats/evals/cases/exclude-dependencies.yaml` | The upstream Go rule judge reads the fixture directly for the offline smoke check in `benchmarks/skills_eval/skill_up_smoke_test.go`. |

Source: https://github.com/alibaba/skill-up/tree/4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f
License: Apache License 2.0, included in `weyra/SKILL_UP_LICENSE.txt`.


## SkillLearnBench (Offline Evaluation Adapter Reference)

The optional runner in `benchmarks/skills_eval/skilllearnbench_runner.py`
registers Weyra in `cxcscmu/SkillLearnBench`, pinned at commit
`726e1f79b96b0cb3d729d0e55a1c847e0b5353ae` (`agents/__init__.py`,
`core/eval_runner.py`, and native task suites `github-repo-analytics` and
`offer-letter-generator`). No upstream SkillLearnBench tasks or verifiers are
modified or embedded in Weyra's online validation gate.
Source: https://github.com/cxcscmu/SkillLearnBench/tree/726e1f79b96b0cb3d729d0e55a1c847e0b5353ae
License: MIT (see upstream repository `LICENSE`).


## Research Design References (Non-Ported)

- **SkillHone** (Tencent, EMNLP 2026 Industry Track, arXiv:2606.08671, commit `773d54d`):
  workflow and conceptual reference for separating runtime issue-driven maintenance
  (`maintenance`) from independent benchmark-driven optimization (`optimization`),
  as well as persistent decision history retrieval in `weyra/skill_evolution.py`.
  No upstream SkillHone stores (`IssueStore` / `PRStore` / `WikiStore`) are ported.
- **Alibaba `skill-up` regression maintenance workflow** (`4eac9f12`,
  `skills/skill-up/references/update.md`):
  workflow reference for runtime `maintenance` gate criteria (current failing
  regression case flips fail -> pass with zero regression on existing cases,
  without requiring strict validation gain on saturated validation sets).
- **LifecycleSkillBench** (arXiv:2611.39662):
  conceptual reference for separating `affected` repair cases from `protected`
  retention cases in `weyra/skill_judge.py` (`CoordinateClosure` is not ported).
