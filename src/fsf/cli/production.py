"""Production source preparation and durable coordination, with fixed diagnostics."""
import json

from fsf.cli.edit import _Parser, _Once, _integer
from fsf.core.edit_store import EditStoreError, edit_lock, read_json
from fsf.core.asset_library import AssetValidationError
from fsf.production.contracts import ProductionError, publish
from fsf.remote.contracts import RemoteError


def main(argv=None):
    parser = _Parser(prog="fsf production")
    commands = parser.add_subparsers(dest="operation",required=True)
    submit = commands.add_parser("film-submit", help="Preflight and start an operator-approved full film")
    submit.add_argument("spec")
    submit.add_argument("--out", required=True, action=_Once)
    submit.add_argument("--dry-run", action="store_true")
    submit.add_argument("--seconds", type=_integer, action=_Once)
    resume = commands.add_parser("film-resume", help="Continue a film execution in a bounded batch")
    resume.add_argument("store")
    resume.add_argument("--seconds", type=_integer, action=_Once)
    commands.add_parser("film-status", help="Read the durable dispatch index").add_argument("store")
    fetch = commands.add_parser("film-fetch", help="Verify and locate a retained accepted artifact")
    fetch.add_argument("store")
    fetch.add_argument("workorder")
    fetch.add_argument("attempt", type=_integer)
    retire = commands.add_parser("film-retire-prepared", help="Retire a proven unsent claim with its current revision")
    cancel_film = commands.add_parser("film-cancel", help="Request cancellation without clearing unconfirmed fees")
    for command in (retire, cancel_film):
        command.add_argument("store")
        command.add_argument("workorder")
        command.add_argument("attempt", type=_integer)
    retire.add_argument("--revision", required=True, type=_integer, action=_Once)
    imported = commands.add_parser("import-control",help="Import a full control movie without conversion")
    imported.add_argument("source")
    imported.add_argument("--out",required=True,action=_Once)
    imported.add_argument("--control-id",required=True,action=_Once)
    verify = commands.add_parser("verify-control",help="Verify the retained source bytes")
    verify.add_argument("bundle")
    rigged = commands.add_parser("verify-rigged-take", help="Verify rendered rig contact, occlusion and window continuity")
    rigged.add_argument("brief")
    rigged.add_argument("windows")
    viewpoint_plan = commands.add_parser("viewpoint-plan", help="Bind a first-person viewpoint brief and a compatible adapter")
    for name in ("brief", "adapter", "source"):
        viewpoint_plan.add_argument(name)
    viewpoint_verify = commands.add_parser("viewpoint-verify", help="Verify a first-person viewpoint receipt and technical delivery")
    for name in ("plan", "receipt", "output"):
        viewpoint_verify.add_argument(name)
    viewpoint_remux = commands.add_parser("viewpoint-remux", help="Repair a viewpoint MP4 container clock without re-encoding")
    for name in ("plan", "receipt", "source", "output"):
        viewpoint_remux.add_argument(name)
    masked = commands.add_parser("repair-masked-video", help="Apply bounded lossless repair from a registered donor")
    for name in ("brief", "review", "specification", "mask_root", "candidate", "donor", "output"):
        masked.add_argument(name)
    temporal = commands.add_parser("repair-temporal-video", help="Detect and repair registered fixed-view regions from the candidate itself")
    for name in ("brief", "profile", "mask_root", "candidate", "directory"):
        temporal.add_argument(name)
    guidance = commands.add_parser("guide-window", help="Route bound review evidence to recheck, repair or acceptance")
    for name in ("brief", "candidate", "review", "capabilities"):
        guidance.add_argument(name)
    take = commands.add_parser("advance-take", help="Resume a take through generation, review and scoped repair")
    for name in ("plan", "state", "adapters"):
        take.add_argument(name)
    segments = commands.add_parser("segments",help="Compile global core and context frame mappings")
    segments.add_argument("bundle")
    segments.add_argument('--qualification-probe',action='store_true',help='Compile an explicitly probe-only unqualified capability')
    for flag in ("capability","shot-id","policy-digest","out"):
        segments.add_argument("--"+flag,required=True,action=_Once)
    split = commands.add_parser("split-artifact",help="Create verified chunks on a worker disk")
    split.add_argument("source");split.add_argument("--out",required=True,action=_Once)
    join = commands.add_parser("assemble-artifact",help="Resume verified chunk assembly")
    join.add_argument("manifest")
    join.add_argument("--chunks",required=True,action=_Once);join.add_argument("--out",required=True,action=_Once)
    transfer = commands.add_parser('transfer-chunks', help='Resume verified chunks between mounted disks')
    transfer.add_argument('manifest')
    transfer.add_argument('--source', required=True, action=_Once)
    transfer.add_argument('--out', required=True, action=_Once)
    create = commands.add_parser("budget-create",help="Create a versioned exact-unit budget")
    create.add_argument("authorization");create.add_argument("--out",required=True,action=_Once)
    inspect = commands.add_parser("budget-inspect",help="Read the current budget without inference")
    inspect.add_argument("ledger")
    reserve = commands.add_parser("budget-reserve",help="Atomically reserve an idempotent task")
    reserve.add_argument("ledger")
    for flag in ("request-id","route","units","frames","binding-digest"):
        reserve.add_argument("--"+flag,required=True,action=_Once)
    for flag in ("shot-id","segment-id","repair-round"):
        reserve.add_argument("--"+flag,action=_Once)
    for name in ("workflow-inspect","pause","resume"):
        op=commands.add_parser(name,help="Inspect or change the finite parent pause state")
        op.add_argument("workflow")
    snap=commands.add_parser('asset-snapshot',help='Fix explicit asset versions in a production snapshot')
    snap.add_argument('selections');snap.add_argument('--library',required=True,action=_Once)
    snap.add_argument('--out',required=True,action=_Once)
    pack=commands.add_parser('pack-export',help='Publish declared fixed assets as a self-contained pack')
    pack.add_argument('snapshot');pack.add_argument('--library',required=True,action=_Once)
    pack.add_argument('--out',required=True,action=_Once)
    pack_check=commands.add_parser('pack-verify',help='Verify every declared pack resource')
    pack_check.add_argument('bundle')
    pack_import = commands.add_parser('pack-import', help='Atomically import a verified immutable pack generation')
    pack_import.add_argument('bundle')
    pack_import.add_argument('--out', required=True, action=_Once)
    pack_import.add_argument('--base', action=_Once)
    delta = commands.add_parser('pack-delta', help='Inspect immutable resource changes between verified packs')
    delta.add_argument('base')
    delta.add_argument('target')
    delivery_profile = commands.add_parser('delivery-profile', help='Write the static Godot reference profile')
    delivery_profile.add_argument('--out', required=True, action=_Once)
    scene = commands.add_parser('scene-inspect', help='Inspect a fixed static pack with operator-pinned native tools')
    scene.add_argument('bundle')
    for flag in ('resource','profile','spatial','rays','tools','out'):
        scene.add_argument('--'+flag, required=True, action=_Once)
    spatial = commands.add_parser('spatial-check', help='Validate local spatial declarations without device attestation')
    spatial.add_argument('spatial')
    spatial.add_argument('--profile', required=True, action=_Once)
    spatial.add_argument('--pack-digest', required=True, action=_Once)
    corpus=commands.add_parser('calibration-corpus',help='Validate operator-supplied double labels and split isolation')
    corpus.add_argument('samples');corpus.add_argument('--out',required=True,action=_Once)
    calibration=commands.add_parser('calibration-check',help='Score exactly the frozen held-out predictions')
    calibration.add_argument('corpus');calibration.add_argument('predictions')
    for flag in ('evaluator-digest','policy-digest'):
        calibration.add_argument('--'+flag,required=True,action=_Once)
    definition=commands.add_parser('workorder-definition',help='Bind a remote definition to an existing production workorder')
    definition.add_argument('workorder')
    for name in ('parameters','inputs','out'):definition.add_argument('--'+name,required=True,action=_Once)
    fulfill=commands.add_parser('fulfill-remote',help='Revalidate a completed remote video and publish its matching Handoff result')
    fulfill.add_argument('workorder');fulfill.add_argument('request')
    for name in ('profile','store','dispatch','out'):fulfill.add_argument('--'+name,required=True,action=_Once)
    fulfill.add_argument('--artifact-id',default='video')
    bind=commands.add_parser('bind-remote-contracts',help='Write a new plan binding generation inputs to their existing QC contracts')
    bind.add_argument('plan');bind.add_argument('--out',required=True,action=_Once)
    world_create=commands.add_parser('world-create',help='Freeze declared spatial/identity/event memory, not visual qualification')
    world_create.add_argument('definition');world_create.add_argument('--out',required=True,action=_Once)
    world_state=commands.add_parser('world-state',help='Inspect global state across segments and chapters')
    world_state.add_argument('world');world_state.add_argument('--frame',required=True,type=_integer,action=_Once)
    world_window=commands.add_parser('world-window',help='Compile immutable world requirements for a global interval')
    world_window.add_argument('world')
    for flag in ('start-frame','end-frame'):world_window.add_argument('--'+flag,required=True,type=_integer,action=_Once)
    world_window.add_argument('--out',required=True,action=_Once)
    for name in ('checkpoint-export','checkpoint-restore','checkpoint-verify'):
        item=commands.add_parser(name,help='Portable generated frame state; never semantic approval')
        item.add_argument('bundle');item.add_argument('--plan',required=True,action=_Once)
        if name!='checkpoint-verify':item.add_argument('--out',required=True,action=_Once)
        if name!='checkpoint-export':item.add_argument('--digest',required=True,action=_Once)
    run=commands.add_parser('run-batch',help='Run a finite durable parent batch through an operator command driver')
    run.add_argument('plan')
    for flag in ('driver','ledger','state'):run.add_argument('--'+flag,required=True,action=_Once)
    run.add_argument('--seconds',type=_integer,action=_Once)
    indexed = commands.add_parser('run-batch-v2', help='Run a bounded batch using an opt-in indexed authority')
    indexed.add_argument('plan')
    indexed.add_argument('--store', required=True, action=_Once)
    indexed.add_argument('--driver', required=True, action=_Once)
    indexed.add_argument('--seconds', type=_integer, action=_Once)
    indexed.add_argument('--delivery', action='store_true')
    indexed.add_argument('--resource-profile', action=_Once)
    resources = commands.add_parser("resource-profile", help="Write an opt-in local resource policy")
    resources.add_argument("--name", choices=("low-memory-v1", "roomy-memory-v1"), required=True, action=_Once)
    resources.add_argument("--out", required=True, action=_Once)
    observation = commands.add_parser("resource-inspect", help="Observe the current owned process tree")
    observation.add_argument("--profile", required=True, action=_Once)
    store_create = commands.add_parser('store-create', help='Create an indexed production authority')
    store_create.add_argument('plan')
    store_create.add_argument('--authorization', required=True, action=_Once)
    store_create.add_argument('--out', required=True, action=_Once)
    migration = commands.add_parser('store-migrate', help='Migrate a declared, quiescent complete budget domain')
    migration.add_argument('manifest')
    migration.add_argument('--out', required=True, action=_Once)
    recovery = commands.add_parser('store-recover', help='Finish a sealed migration cutover without submitting work')
    recovery.add_argument('store')
    recovery.add_argument('--source-root', required=True, action=_Once)
    cancel_store = commands.add_parser('store-cancel', help='Request provider cancellation without releasing unknown fees')
    cancel_store.add_argument('store')
    for name in ('plan','driver','request-id'):
        cancel_store.add_argument('--'+name, required=True, action=_Once)
    cancel_store.add_argument('--epoch', required=True, type=_integer, action=_Once)
    cancel_store.add_argument('--seconds', type=_integer, action=_Once)
    for name in ('store-inspect', 'store-check', 'store-export', 'store-backup', 'store-pause', 'store-resume', 'store-invalidate', 'store-revoke'):
        item = commands.add_parser(name, help='Read or change the indexed production authority')
        item.add_argument('store')
        if name == 'store-inspect':
            item.add_argument('--execution-id', action=_Once)
            item.add_argument('--after', type=_integer, action=_Once)
            item.add_argument('--limit', type=_integer, action=_Once)
        if name in ('store-export', 'store-backup'):
            item.add_argument('--out', required=True, action=_Once)
        if name in ('store-pause', 'store-resume', 'store-invalidate'):
            item.add_argument('--execution-id', required=True, action=_Once)
        if name == 'store-invalidate':
            item.add_argument('--changed', required=True, action=_Once)
    forecast=commands.add_parser('budget-forecast',help='Record a bound-plan automatic worst-case completion estimate')
    forecast.add_argument('ledger')
    for flag in ('remaining-units','plan-digest'):forecast.add_argument('--'+flag,required=True,action=_Once)
    speech=commands.add_parser('speech-check',help='Verify declared ASR/dialogue events against explicit sample policy')
    speech.add_argument('expected')
    for flag in ('transcript','policy'):speech.add_argument('--'+flag,required=True,action=_Once)
    speech_source = speech.add_mutually_exclusive_group(required=True)
    speech_source.add_argument('--artifact-sha256', action=_Once)
    speech_source.add_argument('--audio', action=_Once, help='Bind coverage to the actual PCM WAV')
    recognize = commands.add_parser('speech-recognize', help='Run an authorized operator ASR adapter on actual PCM speech')
    recognize.add_argument('audio')
    for flag in ('expected','recognizer','work','out'):
        recognize.add_argument('--'+flag, required=True, action=_Once)
    recognize.add_argument('--seconds', action=_Once, type=_integer)
    duck=commands.add_parser('ducking-envelope',help='Build explicit additive gain envelope without altering user gain')
    duck.add_argument('coverage')
    for flag in ('track-id','attenuation-millidb','attack-samples','release-samples','out'):duck.add_argument('--'+flag,required=True,action=_Once)
    duck_render = commands.add_parser('ducking-render',help='Render a separate BGM WAV with exact sample envelope lineage')
    duck_render.add_argument('audio')
    duck_render.add_argument('--envelope', required=True, action=_Once)
    duck_render.add_argument('--out', required=True, action=_Once)
    duck_render.add_argument('--seconds', type=_integer, action=_Once)
    rollup=commands.add_parser('quality-rollup',help='Require exact segment/seam/chapter/film coverage without hiding failures')
    rollup.add_argument('manifest');rollup.add_argument('--reports',required=True,action=_Once)
    rollup.add_argument('--out',required=True,action=_Once)
    lt = commands.add_parser('long-take-measure', help='Measure a local analytic whitebox trajectory')
    for field in ('scene', 'action', 'camera', 'observations'):
        lt.add_argument(field)
    lt.add_argument('--out', required=True, action=_Once)
    commands.add_parser('long-take-probe', help='Validate bound single and paired segment observations').add_argument('observations')
    commands.add_parser('long-take-matrix', help='Inspect the declared cross-model test matrix').add_argument('matrix')
    lt_review = commands.add_parser('long-take-review', help='Check an operator review against current artifact bytes')
    for field in ('artifact', 'review', 'policy'):
        lt_review.add_argument(field)
    lt_media = commands.add_parser('long-take-media', help='Measure a video-only long-take master')
    lt_media.add_argument('artifact')
    lt_media.add_argument('--work', required=True, action=_Once)
    lt_media.add_argument('--seconds', type=_integer, action=_Once)
    av = commands.add_parser('feature-av-check', help='Validate bounded rational A/V measurements')
    av.add_argument('measurements')
    av.add_argument('--pcm-files', action=_Once)
    advice = commands.add_parser('feature-advisory', help='Run an operator advisory command with bounded images')
    advice.add_argument('config')
    deliver_feature = commands.add_parser('feature-assemble', help='Assemble and reverify a locally accepted feature')
    deliver_feature.add_argument('store')
    deliver_feature.add_argument('--out', required=True, action=_Once)
    deliver_feature.add_argument('--seconds', type=_integer, action=_Once)
    review_feature = commands.add_parser('feature-review', help='Verify full-playback review bindings')
    for field in ('store', 'artifact', 'review', 'policy'):
        review_feature.add_argument(field)
    try:
        args = parser.parse_args(argv)
        if args.operation == 'feature-assemble':
            from fsf.production.feature_delivery import assemble
            result = assemble(args.store, args.out, seconds=300 if args.seconds is None else args.seconds)
        elif args.operation == 'feature-review':
            import time
            from fsf.production.feature_delivery import review_feature
            result = review_feature(args.store, args.artifact, read_json(args.review),
                                    read_json(args.policy), now=int(time.time()))
        elif args.operation == 'feature-av-check':
            from fsf.production.feature_quality import av_alignment, verify_pcm_alignment
            value = read_json(args.measurements)
            if args.pcm_files:
                pcm = read_json(args.pcm_files)
                result = verify_pcm_alignment(value, pcm['cuts'], pcm['final'])
            else:
                result = av_alignment(value)
        elif args.operation == 'feature-advisory':
            from fsf.production.feature_quality import advisory_call
            config = read_json(args.config)
            result = advisory_call(config['images'], config['argv'], seconds=config.get('seconds', 120))
        elif args.operation == 'long-take-measure':
            from fsf.production.long_take import measure
            value = read_json(args.observations)
            result = measure(read_json(args.scene), read_json(args.action), read_json(args.camera),
                             value['frames'], core_ranges=value['core_ranges'])
            with edit_lock(args.out) as path:
                if path.exists():
                    raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path, result)
        elif args.operation == 'long-take-probe':
            from fsf.production.long_take import probe
            result = probe(read_json(args.observations))
        elif args.operation == 'long-take-matrix':
            from fsf.production.long_take import whitebox_matrix
            value = read_json(args.matrix)
            result = whitebox_matrix(value['model_locks'], value['subjects'], value['runs'])
        elif args.operation == 'long-take-review':
            import time
            from fsf.production.long_take import review_take
            result = review_take(args.artifact, read_json(args.review), read_json(args.policy), now=int(time.time()))
        elif args.operation == 'long-take-media':
            from fsf.production.long_take import technical_take
            result = technical_take(args.artifact, args.work, seconds=300 if args.seconds is None else args.seconds)
        elif args.operation.startswith("film-"):
            from fsf.production.film import run
            if args.operation == "film-submit":
                result = run(args.operation, args.out, spec=read_json(args.spec), dry_run=args.dry_run,
                             seconds=300 if args.seconds is None else args.seconds)
            elif args.operation == "film-resume":
                result = run(args.operation, args.store, seconds=300 if args.seconds is None else args.seconds)
            elif args.operation in {"film-fetch", "film-retire-prepared", "film-cancel"}:
                result = run(args.operation, args.store, workorder=args.workorder, attempt=args.attempt,
                             revision=getattr(args, 'revision', None))
            else:
                result = run(args.operation, args.store)
        elif args.operation == "resource-profile":
            from fsf.production.resources import resource_profile
            result = resource_profile(args.name)
            with edit_lock(args.out) as path:
                if path.exists():
                    raise ProductionError("PRODUCTION_TARGET_EXISTS")
                publish(path, result)
        elif args.operation == "resource-inspect":
            from fsf.production.resources import Governor
            governor = Governor(read_json(args.profile))
            result = governor.observe(force=True)
        elif args.operation.startswith('store-') or args.operation == 'run-batch-v2':
            from pathlib import Path
            from fsf.production.store import ProductionStore
            if args.operation == 'store-create':
                Path(args.out).mkdir(parents=True, exist_ok=True)
                store = ProductionStore.create(args.out, read_json(args.plan), read_json(args.authorization))
                try:result = store.inspect()
                finally:store.close()
            elif args.operation == 'store-migrate':
                from fsf.production.store_migration import migrate_store
                Path(args.out).mkdir(parents=True, exist_ok=True)
                result = migrate_store(read_json(args.manifest), source_root=Path(args.manifest).absolute().parent, output_root=args.out)
            elif args.operation == 'store-recover':
                from fsf.production.store_migration import recover_migration
                result = recover_migration(args.store, source_root=args.source_root)
            else:
                store = ProductionStore(args.store)
                try:
                    if args.operation == 'store-inspect':
                        result = store.inspect(execution=args.execution_id, after=-1 if args.after is None else args.after,
                                               limit=256 if args.limit is None else args.limit)
                    elif args.operation == 'store-check':result = store.check()
                    elif args.operation == 'store-revoke':result = store.revoke()
                    elif args.operation == 'store-export':result = store.export(args.out)
                    elif args.operation == 'store-backup':result = store.backup(args.out)
                    elif args.operation in ('store-pause', 'store-resume'):
                        store.pause(args.execution_id, args.operation == 'store-pause');result = store.inspect()
                    elif args.operation == 'store-invalidate':
                        result = {'affected': store.invalidate(args.execution_id, read_json(args.changed))}
                    elif args.operation == 'store-cancel':
                        from fsf.production.command_driver import CommandDriver
                        from fsf.production.store_runner import cancel_store_request
                        plan = read_json(args.plan)
                        execution = store.execution(plan)
                        root = store.root / 'drivers' / execution
                        root.mkdir(parents=True, exist_ok=True)
                        backend = CommandDriver(read_json(args.driver), plan=plan, state_root=root)
                        result = cancel_store_request(plan, store=store, driver=backend,
                            request_id=args.request_id, epoch=args.epoch,
                            seconds=30 if args.seconds is None else args.seconds)
                    else:
                        from fsf.production.store_runner import run_store_batch
                        from fsf.production.command_driver import CommandDriver
                        plan = read_json(args.plan)
                        execution = store.execution(plan)
                        root = store.root / 'drivers' / execution
                        root.mkdir(parents=True, exist_ok=True)
                        backend = CommandDriver(read_json(args.driver), plan=plan, state_root=root)
                        governor = None
                        if args.resource_profile is not None:
                            from fsf.production.resources import Governor
                            import uuid
                            governor = Governor(read_json(args.resource_profile),
                                report=store.root / "resource-reports" / (uuid.uuid4().hex+".jsonl"))
                        result = run_store_batch(plan, store=store, driver=backend,
                                                 seconds=300 if args.seconds is None else args.seconds,
                                                 delivery=args.delivery, resource_governor=governor)
                finally:store.close()
        elif args.operation=='quality-rollup':
            from fsf.production.quality_rollup import quality_rollup
            result=quality_rollup(read_json(args.manifest),read_json(args.reports))
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path,result)
        elif args.operation in {'world-create','world-state','world-window'}:
            from fsf.production.memory import create_world,state_at,interval_requirements
            if args.operation=='world-state':result=state_at(read_json(args.world),args.frame)
            else:
                result=create_world(read_json(args.definition)) if args.operation=='world-create' else interval_requirements(read_json(args.world),args.start_frame,args.end_frame)
                with edit_lock(args.out) as path:
                    if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                    publish(path,result)
        elif args.operation.startswith('checkpoint-'):
            from fsf.production.sequence_checkpoints import export_checkpoint,restore_checkpoint,verify_checkpoint
            plan=read_json(args.plan)
            if args.operation=='checkpoint-export':result=export_checkpoint(args.bundle,plan,output_root=args.out)
            elif args.operation=='checkpoint-restore':result=restore_checkpoint(args.bundle,plan,output_root=args.out,expected_checkpoint_digest=args.digest)
            else:result=verify_checkpoint(args.bundle,plan,expected_checkpoint_digest=args.digest)
        elif args.operation=='run-batch':
            from pathlib import Path
            from fsf.production.runner import run_batch,validate_plan
            from fsf.production.command_driver import CommandDriver
            from fsf.production.ledger import Ledger
            state=Path(args.state);state.mkdir(parents=True,exist_ok=True)
            plan=read_json(args.plan);validate_plan(plan)
            driver_root=state/'driver';driver_root.mkdir(exist_ok=True)
            driver=CommandDriver(read_json(args.driver),plan=plan,state_root=driver_root)
            result=run_batch(plan,state_root=state,ledger=Ledger(args.ledger),driver=driver,seconds=300 if args.seconds is None else args.seconds)
        elif args.operation=='budget-forecast':
            from fsf.production.ledger import Ledger
            result=Ledger(args.ledger).record_forecast(remaining_worst_units=_integer(args.remaining_units),plan_digest=args.plan_digest)
        elif args.operation == 'ducking-render':
            from fsf.production.ducking_render import render_ducking_wave
            result = render_ducking_wave(args.audio,read_json(args.envelope),output_root=args.out,
                seconds=300 if args.seconds is None else args.seconds)
        elif args.operation == 'speech-recognize':
            from fsf.production.speech_command import recognize_with_command
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                result = recognize_with_command(args.audio,read_json(args.expected),config=read_json(args.recognizer),
                    work_root=args.work,seconds=300 if args.seconds is None else args.seconds)
                publish(path,result)
        elif args.operation=='speech-check':
            from fsf.production.speech import RATE, evaluate_dialogue_coverage, verify_dialogue_pcm
            transcript = read_json(args.transcript)
            artifact_sha256 = args.artifact_sha256
            if args.audio:
                import wave
                from pathlib import Path
                from time import monotonic
                from fsf.production.control import file_identity
                artifact_sha256 = file_identity(args.audio)['sha256']
                try:
                    count = verify_dialogue_pcm(Path(args.audio), monotonic() + 300, require_signal=True)
                except (OSError, EOFError, wave.Error) as exc:
                    raise ProductionError('PRODUCTION_SPEECH_PCM') from exc
                if (RATE, count) != (transcript.get('sample_rate'), transcript.get('sample_count')):
                    raise ProductionError('PRODUCTION_SPEECH_SAMPLE_COUNT')
                if file_identity(args.audio)['sha256'] != artifact_sha256:
                    raise ProductionError('PRODUCTION_SPEECH_SOURCE_CHANGED')
            result=evaluate_dialogue_coverage(read_json(args.expected),transcript,read_json(args.policy),
                                              artifact_sha256=artifact_sha256)
        elif args.operation=='ducking-envelope':
            from fsf.production.speech import build_ducking_envelope
            result=build_ducking_envelope(read_json(args.coverage),target_track_id=args.track_id,
                attenuation_millidb=_integer(args.attenuation_millidb),attack_samples=_integer(args.attack_samples),release_samples=_integer(args.release_samples))
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path,result)
        elif args.operation=='bind-remote-contracts':
            from fsf.production.remote_handoff import bind_remote_contracts
            result=bind_remote_contracts(read_json(args.plan))
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path,result)
        elif args.operation in {'workorder-definition','fulfill-remote'}:
            from fsf.production.remote_handoff import definition_from_workorder,fulfill_remote_video
            if args.operation=='workorder-definition':
                result=definition_from_workorder(read_json(args.workorder),parameters=read_json(args.parameters),inputs=read_json(args.inputs))
                with edit_lock(args.out) as path:
                    if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                    publish(path,result)
            else:
                from fsf.remote.artifacts import ArtifactStore
                result=fulfill_remote_video(read_json(args.workorder),read_json(args.request),profile=read_json(args.profile),
                    store=ArtifactStore(read_json(args.store)),dispatch_directory=args.dispatch,output_root=args.out,artifact_id=args.artifact_id)
        elif args.operation == 'calibration-corpus':
            from fsf.production.quality import validate_corpus
            result=validate_corpus(read_json(args.samples))
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path,result)
        elif args.operation == 'calibration-check':
            from fsf.production.quality import evaluate_holdout
            result=evaluate_holdout(read_json(args.corpus),read_json(args.predictions),
                                    evaluator_digest=args.evaluator_digest,policy_digest=args.policy_digest)
        elif args.operation == "import-control":
            from fsf.production.control import import_control
            result = import_control(args.source,output_root=args.out,control_asset_id=args.control_id)
        elif args.operation == "verify-control":
            from fsf.production.control import verify_control
            result = verify_control(args.bundle)
        elif args.operation == "advance-take":
            from fsf.production.take_workflow import CommandRenderer, advance_take, review_take_commands, take_command
            adapters = read_json(args.adapters)
            plan = {**read_json(args.plan), "adapter_commands": adapters}
            result = advance_take(
                args.state, plan, adapter=CommandRenderer(adapters["renderer"]),
                reviewer=lambda request: review_take_commands(adapters["reviewers"], request, plan["capabilities"]),
                propose=lambda request: take_command(adapters["planner"], "propose", request),
                measure=lambda candidate, brief: take_command(adapters["measure"], "measure",
                                                              {"candidate": candidate, "brief": brief}))
        elif args.operation == "viewpoint-plan":
            from fsf.production.viewpoint import plan

            result = plan(read_json(args.brief), read_json(args.adapter), args.source)
        elif args.operation == "viewpoint-verify":
            from fsf.production.viewpoint import verify

            result = verify(read_json(args.plan), read_json(args.receipt), args.output)
        elif args.operation == "viewpoint-remux":
            from fsf.production.viewpoint import remux

            result = remux(read_json(args.plan), read_json(args.receipt), args.source, args.output)
        elif args.operation == "repair-masked-video":
            from fsf.production.masked_repair import repair_video

            result = repair_video(read_json(args.brief), read_json(args.review), read_json(args.specification),
                                  args.mask_root, args.candidate, None if args.donor == "-" else args.donor, args.output)
        elif args.operation == "repair-temporal-video":
            from fsf.production.temporal_repair import temporal_repair

            result = temporal_repair(read_json(args.brief), read_json(args.profile), args.mask_root,
                                     args.candidate, args.directory)
        elif args.operation == "guide-window":
            from fsf.production.control import file_identity
            from fsf.production.take_guidance import guide_window
            result = guide_window(read_json(args.brief), file_identity(args.candidate)['sha256'],
                                  read_json(args.review), read_json(args.capabilities))
        elif args.operation == "verify-rigged-take":
            from fsf.production.rigged_take import verify_rigged_windows
            result = {"windows": verify_rigged_windows(read_json(args.brief), read_json(args.windows))}
        elif args.operation == "segments":
            from fsf.production.control import verify_control
            from fsf.production.segments import compile_segments
            result = compile_segments(verify_control(args.bundle),read_json(args.capability),
                                      shot_id=args.shot_id,policy_digest=args.policy_digest,qualification_probe=args.qualification_probe)
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError("PRODUCTION_TARGET_EXISTS")
                publish(path,result)
        elif args.operation == "split-artifact":
            from fsf.production.artifacts import split_artifact
            result = split_artifact(args.source,chunk_root=args.out)
        elif args.operation == "assemble-artifact":
            from fsf.production.artifacts import assemble_artifact
            result = assemble_artifact(read_json(args.manifest),chunk_root=args.chunks,output=args.out)
        elif args.operation == 'transfer-chunks':
            from fsf.production.artifacts import transfer_chunks
            result = transfer_chunks(read_json(args.manifest), source_root=args.source, destination_root=args.out)
        elif args.operation == 'delivery-profile':
            from fsf.production.delivery import static_room_profile
            result = static_room_profile()
            with edit_lock(args.out) as path:
                if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                publish(path,result)
        elif args.operation == 'spatial-check':
            from fsf.production.delivery import validate_spatial
            result = validate_spatial(read_json(args.spatial), profile=read_json(args.profile), pack_digest=args.pack_digest)
        elif args.operation == 'scene-inspect':
            from fsf.production.delivery import inspect_static_scene
            result = inspect_static_scene(args.bundle,args.resource,profile=read_json(args.profile),
                spatial=read_json(args.spatial),rays=read_json(args.rays),tools=read_json(args.tools),work_root=args.out)
        elif args.operation == 'pack-import':
            from fsf.production.assets import import_pack
            result = import_pack(args.bundle, output=args.out, base_bundle=args.base)
        elif args.operation == 'pack-delta':
            from fsf.production.assets import pack_delta
            result = pack_delta(args.base, args.target)
        elif args.operation in {'asset-snapshot','pack-export','pack-verify'}:
            from fsf.production.assets import snapshot_assets,export_pack,verify_pack
            if args.operation=='pack-verify':result=verify_pack(args.bundle)
            elif args.operation=='pack-export':result=export_pack(read_json(args.snapshot),library=args.library,output_root=args.out)
            else:
                result=snapshot_assets(read_json(args.selections),library=args.library)
                with edit_lock(args.out) as path:
                    if path.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                    publish(path,result)
        elif args.operation in {"workflow-inspect","pause","resume"}:
            from fsf.production.workflow import Workflow
            workflow=Workflow(args.workflow)
            result=workflow.inspect() if args.operation=="workflow-inspect" else workflow.pause(args.operation=="pause")
        else:
            from fsf.production.ledger import Ledger
            if args.operation == "budget-create":
                result = Ledger(args.out).create(read_json(args.authorization))
            elif args.operation == "budget-inspect":
                result = Ledger(args.ledger).inspect()
            else:
                slot=None
                if any(getattr(args,k) is not None for k in ("shot_id","segment_id","repair_round")):
                    slot={"logical_shot_id":args.shot_id,"segment_id":args.segment_id,
                          "repair_round":_integer(args.repair_round or "")}
                result = Ledger(args.ledger).reserve(args.request_id,route=args.route,worst_units=_integer(args.units),
                    generated_frames=_integer(args.frames),binding_digest=args.binding_digest,generation_slot=slot)
        print(json.dumps({"ok":True,"result":result},ensure_ascii=True))
        return 0
    except ProductionError as exc:
        code = exc.code
    except RemoteError as exc:
        code = exc.code
    except EditStoreError as exc:
        code = "PRODUCTION_LOCK_TIMEOUT" if exc.code == "EDIT_LOCK_TIMEOUT" else "PRODUCTION_INVALID"
    except AssetValidationError:
        code = "PRODUCTION_SOURCE_INVALID"
    except KeyboardInterrupt:
        code = "PRODUCTION_CANCELLED"
    except Exception:
        code = "PRODUCTION_INVALID"
    print(json.dumps({"ok":False,"error":{"code":code,"message":"Operation could not be completed"}}))
    return 130 if code == "PRODUCTION_CANCELLED" else 2
