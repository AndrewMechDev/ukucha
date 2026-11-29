# Local webcam vision improvements

## Objective
Separate person tracking, PPE observations and incident alerts, then reduce conflicting boxes without changing model weights.

## Scope and constraints
Use `ukucha` on `feature/vision-webcam` from `23d135c`. Laptop webcam is the intended runtime; no camera, model inference, tests, builds, downloads or remote operations this session. No ESP32-CAM, sensors, retraining, PR or push. Preserve existing `.atl` and `.claude` changes. Sibling fall-detector is reference only.

## Delivery
Local work-unit commits; no PR slicing or publication (exception-ok). Preserve cohesive changes even when removing the previous routing, fusion and evidence code exceeds the original size estimate. Native RDD mode is off. Functional proof explicitly pending at user request. Static readback and diff checks are permitted.

## Tasks
- [ ] V1: Port observable posture correction and separate person/PPE observations from incident labeling, evidence and notifications. Share semantics across webcam and backend. Acceptance: seated/standing and missing helmet never create a victim; a helmet has no effect on eligibility for an incident.
- [ ] V2: Use one person overlay/identity, independent PPE boxes and fresh, conservative possible-entrapment proposals. Acceptance: stale hazards do not confirm incidents, lone PPE never implies entrapment, and workers with and without helmets can qualify on equivalent human evidence.
- [ ] V3: Validate on native webcam and labeled replay; tune thresholds or consider training only once measured. Deliberately deferred; no live capture or tests now.

## Route and verification
V1/V2: delegated direct, multi-file behavior and schema compatibility; preserve worktree edits. No runnable RED/GREEN now by user instruction. Include focused test cases or document them for later. Work-unit commits and static diff evidence to be recorded. V3 requires separate authorized execution.

## Progress
V1 and V2 are implemented in local work-unit commits and await functional validation. Prior audit verified model hashes; no weights changed.

- `d212086`: observable posture guard and temporal reset.
- `a8f1288`: person and PPE overlays, incident signals, and backend/frontend wiring.
- Parent readback: committed `git diff --check 23d135c HEAD` passed. Local assessment reported medium risk; native review remains off (`disabled/unmanaged`), with no approval claimed.

- A partial, missing or geometrically unreliable pose does not keep fall-history state. Helmet, person and incident observations are independent. Positive helmet association requires an unambiguous head match; an unmatched helmet stays an equipment observation.
- The fall detector supplies person IDs when enabled; PPE tracking supplies them only in PPE-only mode. Display smoothing is per ID and never feeds classification or forces a missing box to stay visible.
- Possible entrapment needs visible human evidence and compatible rubble-mask coverage on two consecutive fresh environment evaluations. Cached environment coordinates are not used. Two flat boxes overlapping, PPE by itself and an entirely hidden person are insufficient. Candidate keys are visual tracks, not a count or confirmation of unique victims.
- Removed automatic victim snapshots/CSV and unvalidated rescue routes. Existing recordings are untouched. The previous role and victim counts remain in the wire schema but no longer repurpose PPE or possible entrapment as confirmed counts.
- Scoped `git diff --check` reported no whitespace errors, and source search found no live callers of the removed classification and routing functions. These checks do not validate Python/TypeScript execution.
- No webcam, models, tests, builds or inference have been run during this task.

## Next step
When validation is authorized, run the standalone demo without a server or rescue inference:

```powershell
.\.venv\Scripts\python.exe .\ukucha_detector.py --cam 0 --no-rescue
```

Before tuning, record repeatable results for:

- Seated and cropped body: neutral or seated; no incident, including after an earlier observed fall.
- Helmet worn, handheld, absent, and head out of view: at most an independent helmet detection; ambiguous matches and hidden equipment must not imply absence or incident. Include two people crossing.
- Observable fall: check that posture confidence and temporal transitions still allow the fall alert, with or without PPE, and that interrupted capture does not accumulate ground time.
- One visible person rectangle and stable ID; no stale box after exit. Compare track changes, duplicate boxes and visual jitter against the baseline.
- Local labeled rescue clips: normal proximity, lone helmet, camera cuts and older masks must not trigger; visible human and fresh mask-boundary evidence should support a **possible** alert regardless of PPE, never a confirmed victim. Compare false alarms, misses and latency by scene. Replay infrastructure and mining-domain calibration remain pending.

## EPP follow-up

- [ ] V4: Diagnose intermittent helmet observations and add local baseline profiling plus an opt-in, bounded helmet-region retry. Route: delegated direct; CLI, detector and deterministic regressions. No live camera, checkpoint execution, uploads, installs, or PR/push in this turn. Keep the current default and weights as reference. Verify deterministic behavior with stubs only if runnable, otherwise record the blocker; webcam efficacy remains pending.
- Acceptance: baseline and candidate are independently selectable; profile distinguishes no accepted helmet from unassociated helmet and reports per-stage latency; helmet retry never bypasses configured acceptance or invents PPE; other observed PPE classes retain neutral labels, with no compliance claim.
- Evidence: supplied annotated screenshots show helmet boxes at 62% and 56%, but no box in three other screenshots. These are examples, not a measured recall rate. SH17 field notes report helmets, earmuffs, gloves and reflective vests as successful examples and ambiguity on specialized mining PPE.
- Delivery: one local work-unit, forecast 200–350 authored lines (guideline, not hard cap); current branch local-only.

### Compare the EPP baseline with the crop retry

Run each command separately under the same framing, lighting, EPP and duration. Press `q` to print the summary; neither command uses a server or rescue inference.

```powershell
.\.venv\Scripts\python.exe .\ukucha_detector.py --cam 0 --no-rescue --profile --show-all-epp
.\.venv\Scripts\python.exe .\ukucha_detector.py --cam 0 --no-rescue --profile --show-all-epp --helmet-roi
```

The profile lists the enabled PPE classes present in the checkpoint and reports p50/p95 processing time and helmet counts from up to the last 600 processed frames, excluding the first ten. Counts separate full-frame misses, final misses, and detected-but-unassociated helmets; they are not accuracy metrics without ground truth. The summary excludes capture wait and display time and does not retain images or person IDs.

The opt-in retry uses the same weights in a separate predictor to avoid mutating the full-frame ByteTrack state. It can run once every third frame, only when no full-frame helmet was accepted and a single person's visible head can define a crop. The returned box must pass the same threshold and head association; positives are not reused in later frames. The trade-off is a second EPP model in RAM/VRAM and extra latency on retry frames.

Implemented and verified with `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_webcam_ppe.py -v`: initial RED from the missing helper import, final GREEN with six synthetic tests. Scoped `git diff --check` passed. No real weights were loaded, and no camera or real model inference was used. Recorded raw replay, recall/false-positive measurement, and YOLO26/ONNX experiments remain pending. If the retry helps, also compare a handheld helmet, no helmet, two people, and distant PPE before changing defaults.

V4 implementation: `924f3c0`. Parent reran the six synthetic tests successfully; committed diff checks passed. Local risk assessment: medium; native review off. Webcam A/B and model accuracy are still pending.

## Simultaneous PPE and track continuity

- [ ] V5: Preserve simultaneous accepted PPE detections in the laptop webcam demo, independently of person tracking. Provide an optional short-lived, class-aware PPE tracker and a way to compare the old full-frame tracker path. Extend the profile for simultaneous classes. Route: delegated direct, source plus synthetic regression tests.
- Acceptance: helmet and glasses can render on the same frame; two objects of one class remain separate; a dropped/upcoming track does not suppress an accepted observation or draw a stale box; camera-visible evidence remains required. Current fall/person and rescue identifiers remain unchanged; no backend, checkpoints, CUDA package, or external changes.
- Observation: helmet and glasses appear separately in the submitted snapshots; they do not establish model recall, a camera-angle cause, or a hard one-object limit. Installed ByteTrack postprocessing can filter out detections without a matched track. Validate real effect with same-scene A/B later.
- Verification: stub-only tests, static diff and no camera/real weights. Local-only work unit, forecast 220–350 authored lines, no PR or push.

### Compare simultaneous equipment detections

Use the laptop webcam, keep fall detection enabled, disable rescue, and leave the optional helmet crop retry off for this comparison. Run one mode at a time with equal lighting, camera angle, and duration, and press `q` for the profile.

```powershell
# Current: display accepted detections; add temporary EPP IDs independently.
.\.venv\Scripts\python.exe .\ukucha_detector.py --cam 0 --no-rescue --profile --show-all-epp --track-epp
# Comparison: use ByteTrack output as the source of EPP observations.
.\.venv\Scripts\python.exe .\ukucha_detector.py --cam 0 --no-rescue --profile --show-all-epp --track-epp --legacy-ppe-track
```

Compare simultaneous helmet/lens frames, accepted boxes by class, and p95 processing time. The profile samples the latest 600 frames after warm-up; totals are observations, not unique items or recall. In a second comparison, change one camera variable at a time (eye-level first, then tilt or distance). A glasses box does not verify safety eyewear.

The fall detector still tracks person IDs; rescue and PPE-only modes retain legacy ByteTrack where its person or body-part IDs are used. `--track-epp` adds transient same-class overlap IDs (`E1`, `E2`, …), retaining a match for up to 450 ms without drawing any absent observation. IDs can change after occlusion or abrupt movement. The crop retry remains optional and compatible with multiple equipment classes.

Implementation present; acceptance on real webcam remains pending. Stub-only regression: `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_webcam_ppe.py -v` observed RED from missing ID tracker and GREEN with nine tests. Scoped `git diff --check` passed. No hardware, actual inference, checkpoints or network used.

V5 implementation: `9b6b1e9`. Parent reran all nine stub tests successfully. Local assessment: medium; native review off. Live comparison remains pending.

## Repeatable clip baseline

- [ ] V6: Replay a local video sequentially through the webcam pipeline and export aggregate benchmark metrics for the legacy PPE route, current route, and optional helmet retry. Route: delegated direct across CLI, profile, regression tests and this document.
- Acceptance: each variation reads the same decoded frames in the same order, timestamps follow the clip rather than processing speed, and headless runs do not open webcam/windows or send live events. The report contains comparable stage timings and PPE counts, not photos or IDs. No weights, thresholds or model versions change. Runtime performance and recall remain unverified until tested with a clean labeled clip.
- Verification: deterministic synthetic tests with fake video and detector boundaries; no real user clips, webcam, or weights. Static diff check. Local-only work-unit commit; no PR or push. Forecast 220–365 authored lines (advisory).

### Compare three runs on one local file

Record a short, unannotated clip (for example, `clip-epp.mp4`) and keep it local. Include helmet and glasses together, a handheld helmet, and an interval without a helmet. Use the same input in all three runs from the repository root:

```powershell
$common = @('--video', '.\clip-epp.mp4', '--headless', '--no-rescue', '--show-all-epp')
.\.venv\Scripts\python.exe .\ukucha_detector.py @common --legacy-ppe-track --profile-json .\epp-legacy.json
.\.venv\Scripts\python.exe .\ukucha_detector.py @common --profile-json .\epp-direct.json
.\.venv\Scripts\python.exe .\ukucha_detector.py @common --helmet-roi --profile-json .\epp-roi.json
```

Check `status`, `processed_frames`, and `sampled_frames` agree before comparing. Reports count accepted boxes by class, simultaneous helmet/glasses, no accepted helmet, association, and retry outcomes. Compare `stages.total.p95_ms` alongside those observations. Timings cover processing and drawing, not decoding, waiting for capture, or displaying a window. Record which frames actually have each item before inferring accuracy. These counts alone are not recall.

Replay does not open a camera or send events. The decoder reads sequentially, uses increasing media timestamps, and falls back to nominal FPS for non-increasing or missing timestamps. It stops with an error if neither gives a usable timeline; check `timing.fallback_frames` when comparing. A decoder read failure after the first frame is treated as EOF; if the clip may be damaged, check the decoded count against the expected length. Headless mode still runs the drawing code so timing includes that work. JSON omits the video filename, images and IDs, excludes the first ten frames, and samples up to the last 600. Use short runs or check `window_truncated`; choose new report paths when repeating the experiment.

Verification: `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_*.py' -v` passed 15 tests after the expected initial RED. A separate synthetic 14-frame, 25 FPS MJPEG file decoded to EOF with 4 sampled frames and all detectors disabled. Scoped `git diff --check` passed. No user video, checkpoint inference or camera was used. Real PPE performance, recall, and YOLO26 comparison remain pending. Rollback scope: CLI/profile, replay tests, profile assertions, and this V6 section.

V6 implementation: `019e790`. Parent reran all 15 tests successfully; final committed diff checks passed. Medium local assessment; native review off. Kept replay, reporting, and their tests together as one 457-line local unit; no PR. Real PPE A/B remains pending.

## Model preparation and simulated dashboard

- [ ] V7: Accept an explicit local person-model checkpoint for opt-in comparisons. Keep YOLOv8n as the default, with the same posture, PPE and rescue behavior. Record model/runtime identity and relevant inference settings in the replay JSON, not private paths. Validate local existing file and fail clearly on misuse or incompatibility. Route: delegated direct. Ramp: synthetic tests only; no weights upgraded/loaded, camera or real benchmark. Forecast 120–220 authored lines.
- [ ] V8: Use the existing mock transport for coherent synthetic sensor series and surface their source in the API and both sensor views. Mock data must be unmistakably simulated, not regulatory readings or hardware validation. No new firmware protocol or frontend random values. In mock mode use no actual camera/hardware/weights or external persistence; keep hardware mode behavior as-is. Route: delegated direct. Check schema, deterministic packet progression, backend WebSocket wiring and frontend types with local tooling. Forecast 200–350 authored lines.

Delivery: two local work units on `feature/vision-webcam`, no PR or push. Existing no-real-clip constraint remains; true model calibration needs representative labeled images later. Native RDD is off. Preserve unrelated `.atl` and `.claude` changes.

### Compare person checkpoints without changing the default

Use an existing local, trusted Ultralytics detection checkpoint with the lowercase `.pt` extension and `person` as class 0. An experimental checkpoint can execute code when loaded; do not use untrusted files. Support for alternative families such as YOLO26 under the currently installed runtime is not verified. The selector does not update dependencies or replace the default.

```powershell
$common = @('--video', '.\clip-epp.mp4', '--headless', '--no-rescue', '--show-all-epp')
.\.venv\Scripts\python.exe .\ukucha_detector.py @common --profile-json .\person-v8.json
.\.venv\Scripts\python.exe .\ukucha_detector.py @common --person-model .\models\candidate.pt --profile-json .\person-candidate.json
```

Keep the clip, device, and settings fixed for the comparison. Reports now store each enabled checkpoint's basename and SHA-256 plus installed Python, Ultralytics, PyTorch, and MediaPipe versions; hashing is outside the timed stages. EPP and rescue checkpoint selection, posture, and thresholds are unchanged. No absolute paths, video filename, or images are written to the report.

V7 source verified: expected RED before implementation (selector and provenance missing), then 20 synthetic tests passed with `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_*.py' -v`. Scoped `git diff --check` passed. No real checkpoint, video, camera, dependency install or runtime calibration was used. Rollback scope: local CLI model selection, replay provenance, associated tests and this V7 section.

V7 implementation: `ec05457`. The parent independently reran all 20 tests. Actual model calibration remains pending.

### Run the simulated dashboard without hardware

Run the backend from the repository root:

```powershell
$env:UKUCHA_USE_MOCK = "1"
$env:CORS_ORIGINS = "http://127.0.0.1:5173"
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

In a second PowerShell, from the repository root:

```powershell
cd frontend
$env:VITE_API_URL = "http://127.0.0.1:8000/api"
$env:VITE_WS_URL = "ws://127.0.0.1:8000"
npm.cmd run dev -- --host 127.0.0.1 --strictPort
```

Open `http://127.0.0.1:5173/unit/ukucha-01` for the dashboard or `http://127.0.0.1:5173/unit/ukucha-01/sensors` for detailed readings. Both show **Datos simulados**. The source is also visible as `env.source` in the stream and `telemetry_source` in `/health`. The backend emits sensor variations over the existing WebSocket, uses a synthetic JPEG feed, and skips hardware connections, model inference, and Supabase persistence. The sample GPS coordinates are not a real fix, PIR motion is not a hardware alert, and both gas values are raw illustrative ADC counts, not calibrated ppm.

V8 verification: the three focused tests initially failed against the old mock/provenance/startup behavior, then passed with `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_simulated_telemetry.py' -v`. All 23 local tests passed with `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_*.py' -v`. The in-process WebSocket used synthetic JPEGs and guarded the real constructors; on Windows the test loop required local loopback for its asyncio socketpair. Existing frontend dependencies built successfully with `npm.cmd run build`. No browser walkthrough, actual sensor, camera or model inference was exercised. Rollback scope: mock transport, API source metadata and startup separation, matching dashboard/sensor labels, mock tests and this V8 section.

V8 implementation: `b82af89`. Parent reran all three focused tests, including mock WebSocket, and checked the committed diff. Both V7 and V8 assessed medium; native review off. Browser walkthrough and real model calibration remain pending.
