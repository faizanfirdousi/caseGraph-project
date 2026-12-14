# CaseGraph Evaluation Ledger

Append-only record of every evaluation run (`src/casegraph/evaluation/runner.py`).

- Backfilled from `data/sqlite/casegraph.sqlite` (`eval_runs`: 11 rows; distinct splits: `['dev', 'fast']`; `split='test'` count: **0**).
- All 11 backfilled pre-Phase0 runs used stub/hashing/regex components and are marked `NOT RESULTS`.

| run_id | started_at | git | config_hash | split | systems | n_q | components | purpose | outcome |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20261213T055143-fast | 2026-12-13T05:51:47+00:00 | n/a | 99fc80e59e1e641e | fast | A,B,C,E | 4 | ext=n/a, ans=stub, emb=hashing-256 | deleted early smoke run (4q, no graph) | NOT RESULTS (deleted smoke run); Acc[A:0.500 B:0.500 C:0.500 E:0.500]; cost=$0.0000 |
| 20261213T055955-fast | 2026-12-13T06:00:21+00:00 | n/a | 9ae7ccab1fd30e3a | fast | A,B,C,D,E,F | 5 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | deleted early smoke run (5q, A-F) | NOT RESULTS (deleted smoke run); Acc[A:0.400 B:0.400 C:0.400 D:0.400 E:0.400 F:0.400]; cost=$0.0000 |
| 20261213T074641-fast | 2026-12-13T07:54:23+00:00 | n/a | 40174c85544fbdd2 | fast | A,B,C,D,E,F | 20 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | pre-Phase0 fast smoke run (20q) | NOT RESULTS; Acc[A:0.450 B:0.450 C:0.450 D:0.450 E:0.450 F:0.450]; cost=$0.0000 |
| 20261213T075549-dev | 2026-12-13T08:33:24+00:00 | n/a | 40174c85544fbdd2 | dev | A,B,C,D,E,F | 100 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | pre-Phase0 dev smoke run (100q) | NOT RESULTS; Acc[A:0.250 B:0.250 C:0.250 D:0.250 E:0.250 F:0.250]; cost=$0.0000 |
| 20261213T085017-fast | 2026-12-13T08:50:29+00:00 | n/a | 40174c85544fbdd2 | fast | D | 1 | ext=regex, ans=stub, emb=n/a, db=kuzu | deleted 1-question smoke run (D) | NOT RESULTS (deleted smoke run); Acc[D:1.000]; cost=$0.0000 |
| 20261213T085036-fast | 2026-12-13T08:50:45+00:00 | n/a | ad66da4095719cf0 | fast | D | 1 | ext=regex, ans=stub, emb=n/a, db=kuzu | deleted 1-question smoke run (D) | NOT RESULTS (deleted smoke run); Acc[D:0.000]; cost=$0.0000 |
| 20261213T085109-fast | 2026-12-13T08:53:39+00:00 | n/a | ad66da4095719cf0 | fast | D | 20 | ext=regex, ans=stub, emb=n/a, db=kuzu | retracted depth=1 ablation (D, 20q) | NOT RESULTS; Acc[D:0.400]; cost=$0.0000 |
| 20261213T085356-fast | 2026-12-13T08:57:37+00:00 | n/a | 40174c85544fbdd2 | fast | D | 20 | ext=regex, ans=stub, emb=n/a, db=kuzu | retracted depth=2 ablation (D, 20q) | NOT RESULTS; Acc[D:0.450]; cost=$0.0000 |
| 20261213T085738-fast | 2026-12-13T09:01:19+00:00 | n/a | 087ccd9332b319ce | fast | D | 20 | ext=regex, ans=stub, emb=n/a, db=kuzu | retracted depth=3 ablation (D, 20q) | NOT RESULTS; Acc[D:0.450]; cost=$0.0000 |
| 20261213T090150-fast | 2026-12-13T09:05:30+00:00 | n/a | 4851f253eeb55c6b | fast | D | 20 | ext=regex, ans=stub, emb=n/a, db=kuzu | retracted answerability-off ablation (D, 20q) | NOT RESULTS; Acc[D:0.000]; cost=$0.0000 |
| 20261213T090530-fast | 2026-12-13T09:12:56+00:00 | n/a | 1d5c175b1bd2bc38 | fast | A,B,C,D,E,F | 20 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | retracted passage-header-off ablation (A-F, 20q) | NOT RESULTS; Acc[A:0.450 B:0.450 C:0.450 D:0.450 E:0.450 F:0.450]; cost=$0.0000 |
| 20261213T191432-fast | 2026-12-13T19:16:21+00:00 | 28722f2 | 9419df847ac1acf2 | fast | A,B,C,D,E,F | 5 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | fast | NOT RESULTS; Acc[A:0.250 B:0.250 C:0.250 D:0.250 E:0.250 F:0.250]; cost=$0.0000 |
| 20261214T122109-dev | 2026-12-14T12:22:17+00:00 | a9d1dad | 9419df847ac1acf2 | dev | A,B,C,D,E,F | 100 | ext=regex, ans=stub, emb=hashing-256, db=kuzu | dev | NOT RESULTS; Acc[A:0.250 B:0.250 C:0.250 D:0.250 E:0.250 F:0.250]; cost=$0.0000 |
