# Multi-clinic deployment record: 2026-10-11

Account: 449952322520. Region: us-east-1. Profile: dental-clinic-learning.
Authoritative checkout: `C:\Users\Shata\Desktop\Dental clinic claude\dental_clinic`.

## Release

- Feature commit: `42b1ed36fa40f8dfc251362ca67f98d004552d19`.
- Build base commit: `5ff2c46fdee279097ec6f7f94c96d1b93be06545`.
- Additional uncommitted test change: `conftest.py` clears Django caches before
  and after each test, preserving within-test throttling assertions.
- Documentation changes were also present in the build; runtime application code
  matches the feature commit. The task-definition image uses the exact digest.
- ECR image tag: `5ff2c46-cachefix`.
- Digest: `sha256:ecec7b0a777a23e91d39b4130ff47e170214236e89ae17cfd9156af212d38fad`.
- Previous ECS task definition: `dental-clinic-web:5`.
- Deployed task definition: `dental-clinic-web:6`.

## Validation and execution

The first image test run returned 272 passed and one failure: the provisioning
login test inherited another test's cached login limit and returned HTTP 429.
After test-cache isolation, the rebuilt image passed all 273 tests in 62.90s.
Django checks passed and migration consistency checks detected no changes.

The owner confirmed existing data is experimental and disposable. The separate
RDS restore drill was skipped. Existing data was preserved by normal migrations.
A manual encrypted snapshot was created after all application writers stopped:
`dental-clinic-pre-multiclinic-20261011-162603`.

Migration task IDs in cluster `dental-clinic`:

| Step | Task ID | Exit code |
| --- | --- | --- |
| Nullable fields and legacy-clinic backfill | df9ced82029d4147ada3ad292f6e8ef3 | 0 |
| Pre-constraint ownership audit | 4d33604974b04fe8a6135b1625c0977a | 0 |
| Remaining mandatory-field migrations | d2f71adcb08e4db3b2211213cc192173 | 0 |
| Post-migration ownership audit | 327593ecb51e4f32ab8ddaede4971d7b | 0 |
| Migration-state verification | 84097a400f494d128f7200a7b072bf6f | 0 |

Both migration-stage audits returned `{"ok":true,"issues":[]}`. All listed
clinic, patient, appointment, and X-ray migrations were applied.

Revision 6 reached COMPLETED with desired/running counts 1/1, pending 0, failed
tasks 0. The homepage returned HTTP 200, `/health/` returned `{"status":"ok"}`,
and the ALB target was healthy.

Final live-audit task: `9bfab349a9ce4adfa26a349dafe78091`.
It exited zero and returned `{"ok":true,"issues":[]}`. Automated release
verification passed. On 2026-10-18 the owner reported: "logged in and checked".

## Manual verification and deployment closeout

The owner confirmed successful login and application checks on 2026-10-18.
This is owner-reported verification; no further individual UI checks are claimed.
On 2026-10-18, after renewing the AWS CLI session, revision 6 was verified COMPLETED
with desired/running counts 1/1 and pending 0. The website health response was
`{"status":"ok"}` and the single ALB target was healthy. ECS deployment circuit
breaker automatic rollback was re-enabled and confirmed with a subsequent
describe-services call. Revision 6 remains deployed. Revision 5 must never be
restarted against the upgraded mandatory-clinic schema.

The RDS restore drill and Cloudinary recovery remain untested. Complete recovery
testing before treating this environment as ready for real patient data. Retain
the pre-migration snapshot during observation and review its deletion deliberately.
This record, the image reference, and test-cache fix are being committed together
on `chore/aws-production-readiness`. No merge to main was performed.
