# Spec Tasks

These are the tasks for [spec.md](spec.md).

> Created: 2026-12-01
> Status: In Progress

## Tasks

### [x] T0005-01: Implement bounded embedding retries

Honor retry headers and budgets, disable nested SDK retries, and propagate
non-retryable or exhausted failures. Cover the policy with mocked tests.

### [x] T0005-02: Pace and observe embedding calls

Add validated configuration, sequential pacing, safe diagnostics, and tests.

### [x] T0005-03: Verify ingestion failure handling

Verify failure prevents new uploads and completion metadata, and run the full
test suite and applicable formatting and lint checks. Local verification:
176 passed and 3 existing deletion-race tests xfailed; Black and flake8 passed.

### [ ] T0005-04: Prepare deployment and operations

Synchronize touched deployable utility copies, document configuration and
recovery, and obtain separate approval for deployment and live testing. The
local mirror and operator documentation are prepared; deployment and live
testing remain pending approval.
