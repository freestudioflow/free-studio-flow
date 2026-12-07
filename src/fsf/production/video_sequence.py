"""Materialize global control windows and durably resume generated frame sequences.

Model providers are explicit callbacks. Checkpoints prove bytes and mapping,
not semantic quality, human approval or model qualification.
"""
from fractions import Fraction
from pathlib import Path
import shutil,tempfile,time
from PIL import Image
from fsf.core.asset_library import _root,_no_links
from fsf.core.edit_store import edit_lock,read_json
from fsf.conformance.media import ensure_media_tools_on_path
from fsf.production.contracts import ProductionError,seal,publish,integer
from fsf.production.control import verify_control,file_identity,_run,inspect_control
from fsf.production.segments import validate_segments
from fsf.production.generation_feedback import new_window_defects
from fsf.production.visibility_buffers import verify_visibility_controls
from fsf.production.window_quality import WindowQuality


def _hashes(folder,count):
    return [file_identity(folder/f'{i:06d}.png')['sha256'] for i in range(count)]


def run_sequence(bundle,plan,*,output_root,generator,seconds=300,max_new_segments=None,allow_probe=False, verifier=None, repair=None, retry_repairs=False, quality=None,visibility_parts=None):
    """Generator(frames, initialized_frames, segment, deadline) returns PIL frames.

    Initialized prefix frames are actual previous generated pixels, never the
    last control frame. The callback must honor its finite deadline. Its model
    identity belongs to the capability lock; no model selection occurs here.
    verifier(frames, segment) returns defect records. repair(frames, segment,
    defects, deadline) may repair only this candidate before one recheck.
    When supplied, the verifier is also applied to resumed checkpoints.
    With retry_repairs, keep repairing and rechecking until the time slice
    ends. A failed candidate is never used as the next segment's prefix.
    """
    integer(seconds,1,5400)
    if max_new_segments is not None:integer(max_new_segments,0,172800)
    plan=validate_segments(plan);source=verify_control(bundle)
    if plan['qualification_scope']=='probe_only' and allow_probe is not True:
        raise ProductionError('PRODUCTION_PROBE_ONLY')
    if any(plan[k]!=source[v] for k,v in [('source_digest','source_digest'),('source_sha256','sha256'),('clock','clock'),('frame_count','frame_count')]):
        raise ProductionError('PRODUCTION_SOURCE_CHANGED')
    visibility = None
    if visibility_parts is not None:
        visibility = verify_visibility_controls(visibility_parts, frame_count=plan['frame_count'])
        if visibility['fps'] * plan['clock']['den'] != plan['clock']['num']:
            raise ProductionError('VISIBILITY_CONTROL_CLOCK')
    if not callable(generator):raise ProductionError('PRODUCTION_BACKEND_REQUIRED')
    if quality is not None:
        if not isinstance(quality, WindowQuality) or verifier is not None or repair is not None:
            raise ProductionError('PRODUCTION_INVALID_WINDOW_GATE')
        repair = quality.repair
        verifier = quality.verify
    if (verifier is not None and not callable(verifier)) or (
            repair is not None and (verifier is None or not callable(repair))) or (
            retry_repairs and repair is None):
        raise ProductionError('PRODUCTION_INVALID_WINDOW_GATE')
    ffmpeg,ffprobe=ensure_media_tools_on_path()
    if not ffmpeg or not ffprobe:raise ProductionError('PRODUCTION_TOOLS_UNAVAILABLE')
    root=_root(output_root);rate=Fraction(source['clock']['num'],source['clock']['den'])
    # The finite model window, rather than full input length, bounds image RAM.
    if max(s['model_frames'] for s in plan['segments'])*source['width']*source['height']*3>256*1024**2:
        raise ProductionError('PRODUCTION_WINDOW_MEMORY_LIMIT')
    end=time.monotonic()+seconds;new=0;accepted=[]
    folder=root/plan['plan_digest'];folder.mkdir(exist_ok=True);_no_links(folder)
    with edit_lock(folder/'.sequence'):
        visibility_receipt = folder/'visibility-controls.json'
        if visibility_receipt.exists():
            if visibility != read_json(visibility_receipt):
                raise ProductionError('VISIBILITY_CONTROL_CHANGED')
        elif visibility is not None:
            if any(folder.glob('segment_*/segment.json')):
                raise ProductionError('VISIBILITY_CONTROLS_NOT_BOUND')
            publish(visibility_receipt, visibility)
        for segment in plan['segments']:
            sid=segment['segment_id'];target=folder/sid;receipt=target/'segment.json'
            left,right=segment['context'];start,stop=segment['core'];prefix=start-left
            initialization=[];initialized=[]
            if segment['depends_on']:
                if segment['depends_on'] != [accepted[-1]['segment']['segment_id']]:
                    raise ProductionError('PRODUCTION_DEPENDENCY_INVALID')
                prior=accepted[-1];prior_left=prior['segment']['context'][0]
                for frame in range(left,start):
                    p=folder/prior['segment']['segment_id']/'frames'/f'{frame-prior_left:06d}.png'
                    initialization.append({'global_frame':frame,'sha256':file_identity(p)['sha256']})
                    with Image.open(p) as image:initialized.append(image.convert('RGB'))
            binding={'plan_digest':plan['plan_digest'],'segment':segment,'initialization':initialization}
            def check_candidate(images):
                if quality is not None:
                    return quality.verify(images, segment, initialized)
                return verifier(images, segment)
            if receipt.exists():
                value=read_json(receipt)
                if (set(value)!={'schema_version',*binding.keys(),'control_frame_hashes','frame_hashes','core_identity','motion_review','checkpoint_digest'}
                        or value['schema_version']!='fsf_video_segment_checkpoint_v1'
                        or seal(value,'checkpoint_digest')!=value or any(value[k]!=v for k,v in binding.items())
                        or _hashes(target/'frames',segment['model_frames'])!=value['frame_hashes']
                        or file_identity(target/'core.mp4')!=value['core_identity']):
                    raise ProductionError('PRODUCTION_CHECKPOINT_CHANGED')
                if verifier is not None:
                    saved = []
                    for index in range(segment['model_frames']):
                        with Image.open(target/'frames'/f'{index:06d}.png') as image:
                            saved.append(image.convert('RGB'))
                    if check_candidate(saved):
                        raise ProductionError('PRODUCTION_WINDOW_REJECTED')
                accepted.append(value);continue
            if (max_new_segments is not None and new>=max_new_segments) or time.monotonic()>=end:
                return {'status':'paused','completed_segments':len(accepted),'new_segments':new,'bundle':plan['plan_digest']}
            scratch=Path(tempfile.mkdtemp(prefix='.segment-',dir=folder))
            try:
                controls=scratch/'control';controls.mkdir()
                # Exact rational global seek with original PTS selection.
                seek=(Fraction(left,1)/rate*1000000).__floor__()
                probe=__import__('json').loads(_run([ffprobe,'-v','error','-show_streams','-of','json',str(Path(bundle)/'control.mp4')],min(30,max(1,end-time.monotonic()))))
                tb=Fraction(probe['streams'][0]['time_base']);tick=Fraction(left,1)/rate/tb
                if tick.denominator!=1:raise ProductionError('PRODUCTION_FRAME_MAPPING')
                args=[ffmpeg,'-nostdin','-v','error','-xerror','-copyts']
                if left:args+=['-ss',f'{seek//1000000}.{seek%1000000:06d}']
                args+=['-i',str(Path(bundle)/'control.mp4'),'-vf',f'select=gte(pts\\,{tick.numerator})',
                       '-fps_mode','passthrough','-frames:v',str(right-left),'-threads','1','-start_number','0',str(controls/'%06d.png')]
                _run(args,max(1,end-time.monotonic()))
                frames=[]
                control_hashes=_hashes(controls,right-left)
                for i in range(right-left):
                    with Image.open(controls/f'{i:06d}.png') as image:frames.append(image.convert('RGB'))
                frames += [frames[-1].copy() for _ in range(segment['padding_frames'])]
                generated=list(generator(frames,initialized,segment,end))
                repair_history = []
                adaptive = quality is not None and quality.adaptive_generation
                repair_journal = folder / f'{sid}.repairs.json'
                if adaptive and repair_journal.exists():
                    record = read_json(repair_journal)
                    if (record != seal(record, 'repair_digest') or record.get('binding') != binding
                            or not isinstance(record.get('attempts'), list)):
                        raise ProductionError('PRODUCTION_REPAIR_HISTORY_CHANGED')
                    repair_history = record['attempts']
                    for entry in repair_history:
                        entry['previous_execution'] = True
                def validate_frames(candidate):
                    if len(candidate) != segment['model_frames'] or any(
                            not isinstance(image, Image.Image)
                            or image.size != (source['width'], source['height']) for image in candidate):
                        raise ProductionError('PRODUCTION_MODEL_FRAMES')

                validate_frames(generated)
                if verifier is not None:
                    defects = check_candidate(generated)
                    while defects and repair is not None:
                        if retry_repairs and time.monotonic() >= end:
                            return {'status':'paused','completed_segments':len(accepted),'new_segments':new,'bundle':plan['plan_digest']}
                        before = len(repair_history)
                        if quality is not None:
                            candidate = quality.repair(generated, segment, defects, end, history=repair_history)
                        else:
                            candidate = list(repair(generated, segment, defects, end))
                        validate_frames(candidate)
                        measured = check_candidate(candidate)
                        introduced = new_window_defects(defects, measured) if adaptive else []
                        if not introduced:
                            generated, defects = candidate, measured
                        for entry in repair_history[before:]:
                            entry["remaining_defect_count"] = len(measured)
                            if adaptive:
                                entry["recheck"] = {"retained": not introduced, "defects": measured,
                                                    "introduced": introduced}
                        if adaptive and len(repair_history) != before:
                            publish(repair_journal, seal({
                                'binding': binding, 'attempts': repair_history,
                            }, 'repair_digest'))
                        if not retry_repairs:
                            break
                    if defects:
                        raise ProductionError('PRODUCTION_WINDOW_REJECTED')
                rendered=scratch/'frames';rendered.mkdir()
                for i,image in enumerate(generated):
                    image.convert('RGB').save(rendered/f'{i:06d}.png')
                _run([ffmpeg,'-nostdin','-v','error','-framerate',str(rate),'-start_number',str(prefix),
                      '-i',str(rendered/'%06d.png'),'-frames:v',str(stop-start),'-an','-c:v','libx264',
                      '-preset','fast','-crf','18','-pix_fmt','yuv420p','-bf','0',
                      '-video_track_timescale',str(rate.numerator),'-threads','1',str(scratch/'core.mp4')],max(1,end-time.monotonic()))
                value=seal({'schema_version':'fsf_video_segment_checkpoint_v1',**binding,
                            'control_frame_hashes':control_hashes,'frame_hashes':_hashes(rendered,segment['model_frames']),
                            'core_identity':file_identity(scratch/'core.mp4'),'motion_review':'not_reviewed'},'checkpoint_digest')
                shutil.rmtree(controls)
                publish(scratch/'segment.json',value)
                if repair_history:
                    publish(scratch/'repairs.json', seal({
                        'checkpoint_digest': value['checkpoint_digest'],
                        'attempts': repair_history,
                    }, 'repair_digest'))
                if target.exists():raise ProductionError('PRODUCTION_TARGET_EXISTS')
                scratch.rename(target);accepted.append(value);new+=1
            finally:
                if scratch.exists():shutil.rmtree(scratch)
        if verify_control(bundle)!=source:raise ProductionError('PRODUCTION_SOURCE_CHANGED')
        complete=folder/'sequence.json'
        if complete.exists():
            value=read_json(complete)
            if (seal(value,'receipt_digest')!=value or value['checkpoints']!=[v['checkpoint_digest'] for v in accepted]
                    or file_identity(folder/'movie.mp4')!=value['output']):
                raise ProductionError('PRODUCTION_CHECKPOINT_CHANGED')
            return {**value,'new_segments':new,'status':'completed','bundle':plan['plan_digest']}
        listing=folder/'master-frames.txt'
        _no_links(folder)
        if listing.exists() or listing.is_symlink():
            _no_links(listing)
        with listing.open('w', encoding='utf-8', newline='\n') as stream:
            for segment in plan['segments']:
                start, stop = segment['core']
                left = segment['context'][0]
                for index in range(start-left, stop-left):
                    if time.monotonic() >= end:
                        raise ProductionError('PRODUCTION_DEADLINE_EXCEEDED')
                    stream.write(f"file '{segment['segment_id']}/frames/{index:06d}.png'\n")
        partial=folder/'movie.partial.mp4'
        if partial.exists() or partial.is_symlink():
            _no_links(partial)
        _run([ffmpeg,'-nostdin','-v','error','-r',str(rate),'-f','concat','-safe','1','-i',str(listing),
              '-vf',f'setpts=N*{rate.denominator}/({rate.numerator}*TB)',
              '-fps_mode','cfr','-enc_time_base',f'{rate.denominator}/{rate.numerator}',
              '-r',str(rate),
              '-c:v','libx264','-preset','fast','-crf','18','-pix_fmt','yuv420p','-bf','0',
              '-video_track_timescale',str(rate.numerator),'-threads','1','-y',str(partial)],max(1,end-time.monotonic()))
        check=folder/'final-decode';check.mkdir(exist_ok=True)
        measured=inspect_control(partial,check,timeout=max(1,int(end-time.monotonic())))
        if measured['frame_count']!=source['frame_count'] or measured['clock']!=source['clock']:
            raise ProductionError('PRODUCTION_FRAME_MAPPING')
        for value in accepted:
            segment = value['segment']
            for index in range(segment['core'][0]-segment['context'][0],
                               segment['core'][1]-segment['context'][0]):
                if time.monotonic() >= end:
                    raise ProductionError('PRODUCTION_DEADLINE_EXCEEDED')
                frame = folder / segment['segment_id'] / 'frames' / f'{index:06d}.png'
                if file_identity(frame)['sha256'] != value['frame_hashes'][index]:
                    raise ProductionError('PRODUCTION_SOURCE_CHANGED')
        partial.replace(folder/'movie.mp4')
        value=seal({'plan_digest':plan['plan_digest'],'checkpoints':[v['checkpoint_digest'] for v in accepted],
                    'output':file_identity(folder/'movie.mp4'),'measured':measured,
                    'encoding_source':'lossless_core_png',
                    'qualification_scope':plan['qualification_scope'],'motion_review':'not_reviewed',
                    'semantic_quality':'not_evaluated'},'receipt_digest')
        publish(complete,value)
        return {**value,'status':'completed','new_segments':new,'bundle':plan['plan_digest']}
