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
