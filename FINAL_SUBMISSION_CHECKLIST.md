# ForgeHacks final submission gate

**Engineering GO for the local demonstration. Final submission NO-GO until publication and eligibility checks are resolved.**

Deadline **27 December 2026, 10:30 PM IST** (12:00 PM EST). The [event overview](https://forgehacks-december-2026.devpost.com/) specifies a public video of up to three minutes and accessible source. The [rules](https://forgehacks-december-2026.devpost.com/rules) cover student status, team size, originality and existing projects.

## Verified locally on 26 December IST

- [x] Correct branch `forgehacks/sentinel-2026`. Starting point `e2d59f1`. Judge implementation `a69d32a`. Local baseline tag `v0.1-november-baseline` resolves to `a6d6024`.
- [x] Full regression **133 passed, 2 skipped in 71.54s** (re-verified Dec 27 IST via `scripts/verify_release.py`). `ruff check ablate tests/guard scripts` and `npm --prefix ui run build` (`tsc --noEmit && vite build`) both passed cleanly. Optional PostgreSQL and read-only Stripe checks skipped because the release script removes their environment variables. Historical [connectivity result](STRIPE_VERIFICATION.md#test-history) retained.
- [x] [Refund inbox](docs/media/refund-inbox.png) checked with simulated payments. Browser journeys included new orders, partial refunds, changed retries, recovery, approval and decline, policy caps, receipt download, internal notes, replies and closed requests.
- [x] Tested the Protection view across eight viewport widths, including receipt filters, lock inspection, recorded Stripe and Gemini details, and navigation back to the affected order. Replayed identical requests after recovery and direct refunds. Confirmed that reply drafts survived retries.
- [x] [Static website](docs/PUBLIC_SITE.md) built locally. Chrome checked layouts at 291–1440 px, both retry choices, six case dialogs, trace, guide, film and captions. Public hosting and capacity remain unverified.
- [x] Lint passed. Four guard modules and two previously existing test modules with line wrapping were checked for identical Python syntax trees against `e2d59f1`.
- [x] [Benchmark evidence](STRIPE_VERIFICATION.md) unchanged. Stripe 6/6 including the duplicate control, eight receipt checksums, seven authorized protected refunds and no additional protected refunds. Earlier failures, the separate Gemini trace, frozen comparison and 5/6 additional-case result remain available.
- [x] Clean local clone, fresh Python 3.12 environment, pinned direct demo dependencies, `pip check`, health, evidence endpoint, local simulation and operator page. Chrome checks at 1280 × 720 and 390 × 844 covered all tabs and six dialogs. No project credentials were needed.
- [x] [Recording](docs/media/Ablate-Sentinel.mp4) lasts 174.52 seconds, below the 175-second project cap. H.264 1280 × 720, AAC narration and [English captions](docs/media/Ablate-Sentinel.srt). Full decode, visual sampling and narration review passed. Measured −16.2 LUFS integrated and −1.4 dBFS true peak. No credential entry or dashboard appeared.
- [x] Scoped credential review of tracked text and reachable history, release media and evidence. Pattern matches were placeholders, environment references and synthetic test values. No exposed credential identified. Local `.env`, private SQLite runs, untracked paper folders and media intermediates excluded. This is a bounded scan.
- [x] [Devpost copy](DEVPOST_SUBMISSION.md), AI + Cybersecurity recommendation, [contribution record and organizer draft](FORGEHACKS_CONTRIBUTIONS.md), [mock review](docs/MOCK_JUDGING.md), diagrams and gallery screenshots prepared.

## External gates

- [x] Release branch `forgehacks/sentinel-2026` (also pushed as default `main`) and baseline tag `v0.1-november-baseline` published to public repository [Sivaguru-2008/ablate-sentinel](https://github.com/Sivaguru-2008/ablate-sentinel).
- [ ] Verify the release URL, source, README, media and tag from a signed-out session. Avoid changes to the default branch.
- [ ] Authorize a video host and account. Upload the MP4, add captions and check public playback without sign-in from start to finish. Insert the verified address in Devpost and the README. A repository MP4 alone does not satisfy the event’s hosted-video requirement.
- [ ] Confirm student status, team of one to four, age and consent where applicable, all members listed, no conflicting team submission and any October participation. Disclose prior work. Organizer clarification is drafted and unsent. No organizer approval is claimed.
- [ ] Confirm the selected track in Devpost is **AI + Cybersecurity**. Paste the prepared copy, remove editor notes, verify both links and attach screenshots. No deployment URL is required.
- [ ] Obtain submission authorization and verify the submitted project page before the deadline.

## Reproduction log

From the repository root in the existing development environment, the following commands passed.

```powershell
.\.venv\Scripts\python.exe scripts/verify_release.py
.\.venv\Scripts\ruff.exe check ablate tests/guard scripts
git diff --exit-code e2d59f1 -- benchmarks/results
git rev-parse 'v0.1-november-baseline^{commit}'
```

The test runner executes `python -m pytest -q -rs --tb=short` against an isolated loopback backend and temporary databases. An initial run with new tests reported 2 failures, 116 passes and 2 skips. A substring check misread ordinary text as an ID, and intercepting connections before event-loop setup blocked a Windows internal socket. Correcting the two test fixtures yielded 118 passes twice without changing the financial expectations.

For the demo, a new virtual environment installed `mcp==2.3.0` and `PyYAML==6.0.5`. The following commands reproduce the local checkout check in fresh directories. The [README](README.md) provides the shorter user path.

```powershell
git clone --no-local --single-branch --branch forgehacks/sentinel-2026 . ..\sentinel-check
cd ..\sentinel-check
python -m venv ..\demo-env
..\demo-env\Scripts\python.exe -m pip install -r requirements-demo.txt
..\demo-env\Scripts\python.exe -m pip check
..\demo-env\Scripts\python.exe -m ablate.sentinel_server --port 18849 --db ..\review.db
```

The recording passed these checks. The decode command exited successfully without errors.

```powershell
ffprobe -v error -show_entries stream=codec_name,width,height,duration:format=duration,size -of json docs/media/Ablate-Sentinel.mp4
ffmpeg -v error -xerror -i docs/media/Ablate-Sentinel.mp4 -map 0:v -map 0:a -f null -
```

## Publication log · executed

Release branch `forgehacks/sentinel-2026` (also pushed as default `main`) and baseline tag `v0.1-november-baseline` are published to [Sivaguru-2008/ablate-sentinel](https://github.com/Sivaguru-2008/ablate-sentinel). Before any future release push, recheck remote refs without force:

```powershell
git ls-remote --refs origin refs/heads/forgehacks/sentinel-2026 refs/tags/v0.1-november-baseline
git push --atomic origin refs/heads/forgehacks/sentinel-2026:refs/heads/forgehacks/sentinel-2026 refs/tags/v0.1-november-baseline:refs/tags/v0.1-november-baseline
```
