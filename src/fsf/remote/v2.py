"""Additive remote v2 contracts and worker over immutable artifact references."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import zipfile
import stat

from fsf import __version__
from fsf.core.asset_library import _root,_no_links
from fsf.core.edit_store import edit_lock,read_json
from fsf.executors.subprocess_safety import run_safe_subprocess
from fsf.remote.contracts import (RemoteError, directory_size_bytes,seal,digest,sha,write_json,safe_path,reject_inline_credentials,
    validate_recipe as recipe_v1,validate_profile as profile_v1,compile_child_plan)
from fsf.remote.artifacts import (ArtifactStore,shape,validate_reference,store_public_identity)
from fsf.remote.gpu import authorize_gpu,cuda_inventory


def worker_identity():
    root=Path(__file__).resolve().parents[1]
    return digest({p.relative_to(root).as_posix():sha(p) for p in sorted(root.rglob('*'))
                   if p.is_file() and p.suffix in {'.py','.json'} and '__pycache__' not in p.parts})


def wheel_identity(path):
    with zipfile.ZipFile(path) as archive:
        return digest({name[4:]:hashlib.sha256(archive.read(name)).hexdigest() for name in sorted(archive.namelist())
                       if name.startswith('fsf/') and Path(name).suffix in {'.py','.json'} and '__pycache__' not in name.split('/')})


def verify_worker_wheel(path, reference, expected_core):
    """Inspect bytes without importing or installing the worker."""
    from email.parser import Parser
    expected_name='free_studio_flow-'+__version__+'-py3-none-any.whl'
    if Path(reference['object_key']).name!=expected_name:raise RemoteError('REMOTE_WHEEL')
    try:
        with zipfile.ZipFile(path) as archive:
            names=archive.namelist()
            if len(names)!=len(set(names)) or len(names)>4096 or sum(i.file_size for i in archive.infolist())>64*1024*1024:
                raise RemoteError('REMOTE_WHEEL')
            if any(n.startswith(('/', '\\')) or '\\' in n or '..' in n.split('/') for n in names):raise RemoteError('REMOTE_WHEEL')
            namespace='free_studio_flow-'+__version__+'.dist-info/'
            if (any(not n.startswith(('fsf/',namespace)) for n in names)
                    or any(i.flag_bits&1 or stat.S_ISLNK(i.external_attr>>16) for i in archive.infolist())):
                raise RemoteError('REMOTE_WHEEL')
            metas=[n for n in names if n.endswith('.dist-info/METADATA')]
            if len(metas)!=1 or archive.getinfo(metas[0]).file_size>65536:raise RemoteError('REMOTE_WHEEL')
            meta=Parser().parsestr(archive.read(metas[0]).decode('utf-8'))
            if meta['Name']!='free-studio-flow' or meta['Version']!=__version__:raise RemoteError('REMOTE_WHEEL')
        if wheel_identity(path)!=expected_core:raise RemoteError('REMOTE_STALE_WHEEL')
    except (OSError,ValueError,zipfile.BadZipFile,UnicodeError):raise RemoteError('REMOTE_WHEEL') from None


def validate_recipe(value):
    version=value.get('schema_version') if value.get('schema_version') in {'fsf_remote_recipe_v3','fsf_remote_recipe_v4'} else 'fsf_remote_recipe_v2'
    shape(value,version);reject_inline_credentials(value)
    if seal(value,'recipe_digest')['recipe_digest']!=value['recipe_digest']:raise RemoteError('REMOTE_INTEGRITY')
    from fsf.remote.extensions import project_recipe,validate_extensions
    recipe_v1(project_recipe(value))
    if any(spec['artifact_id'] in {'environment','child_journal'} for step in value['steps'] for spec in step['outputs']):raise RemoteError('REMOTE_DUPLICATE_ID')
    render=value['execution_requirements']['render']
    if version=='fsf_remote_recipe_v3':
        from fsf.remote.model_evidence import validate_model_lock
        validate_model_lock(value['execution_requirements'])
        declared={s['path'] for step in value['steps'] for s in step['outputs']}
        if value['execution_requirements']['model']['receipt_path'] not in declared:raise RemoteError('REMOTE_OUTPUTS')
    if version=='fsf_remote_recipe_v4':
        validate_extensions(value)
        declared={s['path'] for step in value['steps'] for s in step['outputs']}
        if value['execution_requirements']['model']['receipt_path'] not in declared:raise RemoteError('REMOTE_OUTPUTS')
    if render['device']=='cpu':
        if render['backend']!='none' or render['device_count'] or render['min_vram_mb']:raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
    elif render['backend']!='cuda' or not 1<=render['device_count']<=16 or render['min_vram_mb']<1:raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
    if 'schedule_digest' in value['execution_requirements']:
        if render['device']!='gpu' or not any(i['artifact_id']=='gpu_schedule' and i['role']=='data' for i in value['inputs']):
            raise RemoteError('REMOTE_GPU_SCHEDULE_IDENTITY')
    return copy.deepcopy(value)


def child_plan(recipe):
    recipe=validate_recipe(recipe)
    from fsf.remote.extensions import project_recipe
    plan=compile_child_plan(project_recipe(recipe))
    plan['request_id']='child_'+recipe['recipe_digest'][:24]
    for step in plan['steps']:step['inputs']['recipe_digest']=recipe['recipe_digest']
    return plan


def validate_profile(value,store=None):
    schema=value.get('schema_version') if value.get('schema_version') in {'fsf_remote_profile_v3','fsf_remote_profile_v4','fsf_remote_profile_v5'} else 'fsf_remote_profile_v2'
    shape(value,schema);reject_inline_credentials(value)
    if schema=='fsf_remote_profile_v5':
        from fsf.remote.streaming import validate_limits
        validate_limits(value['limits'])
        if (value['policy']['gpu'] or value['settings'].get('activation_mode','api_push')!='api_push'
                or store is not None and store.profile['schema_version']!='fsf_kaggle_native_store_v2'):
            raise RemoteError('REMOTE_LIMITS_ROUTE')
    if schema=='fsf_remote_profile_v4':
        from fsf.remote.destination import resolve
        resolve(value)
    base={k:v for k,v in value.items() if k not in {'gpu_limits','store_binding','group_limits','allocation','allow_recipe_experiments','destination','limits'}}
    base=copy.deepcopy(base)
    if value['transport']=='command':
        from fsf.remote.command_adapter import validate_settings
        validate_settings(value['settings'])
        base['transport']='local'
        base['settings']={'python':sys.executable,'worker_root':value['settings']['cwd']}
    if value['transport']=='kaggle':
        from fsf.remote.destination import resolve
        resolve(value)
        native_slot=base['settings'].pop('native_notebook',None)
        if native_slot is not None and (not isinstance(native_slot,str) or not re.fullmatch(r'fsf-[a-z0-9][a-z0-9-]{0,70}',native_slot)):
            raise RemoteError('REMOTE_KAGGLE_WORKER_NOTEBOOK')
        image=base['settings'].pop('docker_image',None)
        if image is not None and (not isinstance(image,str) or not re.fullmatch(r'gcr\.io/kaggle(?:-private-byod|-gpu-images)?/python@sha256:[0-9a-f]{64}',image)):
            raise RemoteError('REMOTE_KAGGLE_IMAGE_PIN')
        activation=base['settings'].pop('activation_mode','api_push')
        if activation not in {'api_push','agent_browser'}:
            raise RemoteError('REMOTE_KAGGLE_ACTIVATION_MODE')
        worker_notebook=base['settings'].pop('worker_notebook',None)
        if worker_notebook is not None and (not isinstance(worker_notebook,str) or not re.fullmatch(r'fsf-worker-[a-z0-9][a-z0-9-]{0,47}',worker_notebook)):
            raise RemoteError('REMOTE_KAGGLE_WORKER_NOTEBOOK')
        if activation=='agent_browser' and worker_notebook is None:
            raise RemoteError('REMOTE_KAGGLE_WORKER_NOTEBOOK')
        accelerator=base['settings'].pop('accelerator',None)
        if accelerator is None or (value['gpu_limits']['allowed'] and not re.fullmatch('[A-Za-z0-9_-]{1,96}',accelerator)):
            raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
    base['schema_version']='fsf_remote_profile_v1';profile_v1(base)
    binding=value['store_binding']
    for name in ('input_prefix','output_prefix'):
        from fsf.remote.artifacts import _key
        if not binding[name].endswith('/'):raise RemoteError('REMOTE_STORE_NAMESPACE')
        _key(binding[name][:-1])
    if value['gpu_limits']['allowed']!=value['policy']['gpu']:raise RemoteError('REMOTE_GPU_NOT_AUTHORIZED')
    if store:
        if binding['store_id']!=store.profile['store_id'] or binding['config_digest']!=store_public_identity(store.profile):
            raise RemoteError('REMOTE_STORE_FORBIDDEN')
        for name in ('input_prefix','output_prefix'):
            if not any(binding[name].startswith(p) for p in store.profile['read_prefixes']):raise RemoteError('REMOTE_STORE_FORBIDDEN')
    return copy.deepcopy(value)


def validate_request(request,store=None,*,require_installed_worker=True):
    """Check the sealed wire contract; executors additionally attest their installed code."""

    schema=request.get('schema_version') if request.get('schema_version') in {'fsf_remote_request_v3','fsf_remote_request_v4','fsf_remote_request_v5'} else 'fsf_remote_request_v2'
    shape(request,schema);reject_inline_credentials(request)
    if seal(request,'request_digest')['request_digest']!=request['request_digest']:raise RemoteError('REMOTE_INTEGRITY')
    if schema=='fsf_remote_request_v5':
        from fsf.remote.streaming import validate_limits
        limits=validate_limits(request['limits'])
        if digest(limits)!=request['limits_digest']:
            raise RemoteError('REMOTE_LIMITS_MISMATCH')
        if request['policy']['gpu'] or store is not None and store.profile['schema_version']!='fsf_kaggle_native_store_v2':
            raise RemoteError('REMOTE_LIMITS_ROUTE')
        if (sum(item['reference']['size_bytes'] for item in request['inputs'])>limits['input_bytes']
                or request['worker_wheel']['size_bytes']>limits['worker_package_bytes']):
            raise RemoteError('REMOTE_SIZE_LIMIT')
        if request['policy']['deadline_seconds']>limits['seconds']:
            raise RemoteError('REMOTE_LIMITS_MISMATCH')
    recipe=validate_recipe(request['recipe'])
    if (request['child']['plan']!=child_plan(recipe)
            or require_installed_worker and (request['fsf_version']!=__version__
                or request['worker_core_sha256']!=worker_identity())):
        raise RemoteError('REMOTE_WORKER_VERSION')
    binding=digest({'parent':request['parent'],'recipe':recipe['recipe_digest'],'inputs':request['inputs'],'segment':request['segment']})
    if request['child']!={'job_id':'child_'+binding[:24],'run_id':'run_'+binding[24:48],'attempt_id':request['parent']['attempt_id'],'plan':child_plan(recipe)}:
        raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
    from fsf.remote.preflight import validate_definition
    from fsf.remote.extensions import project_recipe,validate_presence
    present={a['artifact_id'] for a in request['inputs']}
    validate_presence(recipe,present)
    projection=project_recipe(recipe,present)
    definition={k:request[k] for k in ('parent','parameters','video_condition','consistency_requirements','expected_media_contract')}
    definition['inputs']={a['artifact_id']:a['path'] for a in request['inputs']}
    validate_definition(definition,projection)
    segment=request['segment']
    from fractions import Fraction
    frame_limit=172800 if request['schema_version'] in {'fsf_remote_request_v3','fsf_remote_request_v4'} else 96
    if segment['end_frame']<=segment['start_frame'] or segment['end_frame']-segment['start_frame']>frame_limit or Fraction(**{'numerator':segment['clock']['num'],'denominator':segment['clock']['den']}) not in {Fraction(24),Fraction(24000,1001)}:
        raise RemoteError('REMOTE_SEGMENT_MAPPING')
    if request['policy']['gpu']!=(recipe['execution_requirements']['render']['device']=='gpu'):
        raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
    expected={a['artifact_id']:a for a in recipe['inputs']}
    seen=set()
    for item in request['inputs']:
        identifier=item['artifact_id'];reference=item['reference']
        if identifier in seen or identifier not in expected or reference['artifact_id']!=identifier or reference['role']!=expected[identifier]['role'] or reference['media_type']!=expected[identifier]['media_type']:
            raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
        seen.add(identifier)
        from fsf.core.asset_library import _path_parts
        parts=_path_parts(item['path'])
        if len(parts)!=2 or parts[0]!='inputs' or not parts[1].startswith(identifier+'.'):raise RemoteError('REMOTE_PATH')
    validate_presence(recipe,seen)
    all_refs=[request['worker_wheel'],*(a['reference'] for a in request['inputs'])]
    if request['worker_wheel']['artifact_id']!='worker_wheel' or request['worker_wheel']['role']!='worker_wheel':raise RemoteError('REMOTE_WHEEL')
    filename=Path(request['worker_wheel']['object_key']).name
    if filename!='free_studio_flow-'+request['fsf_version']+'-py3-none-any.whl' or request['worker_wheel']['size_bytes']>64*1024*1024:
        raise RemoteError('REMOTE_WHEEL')
    if store:
        if request['store_binding']['config_digest']!=store_public_identity(store.profile):raise RemoteError('REMOTE_STORE_FORBIDDEN')
        total=0
        for ref in all_refs:
            validate_reference(ref,store.profile)
            if not ref['object_key'].startswith(request['store_binding']['input_prefix']):raise RemoteError('REMOTE_STORE_FORBIDDEN')
            total+=ref['size_bytes']
        if total>store.profile['max_total_bytes']:raise RemoteError('REMOTE_SIZE_LIMIT')
    return copy.deepcopy(request)


def _recipe_allowed(recipe,profile):
    return (recipe['recipe_digest'] in profile['approved_recipes'] or
            profile['schema_version'] in {'fsf_remote_profile_v3','fsf_remote_profile_v4'} and profile.get('allow_recipe_experiments') is True)


def check_authorization(request,profile,store,*,new_submission=True):
    profile=validate_profile(profile,store)
    request=validate_request(request,store,require_installed_worker=new_submission)
    if os.environ.get('FSF_REMOTE_DEPTH'):raise RemoteError('REMOTE_NESTING_FORBIDDEN')
    if not profile['authorized'] or request['profile_id']!=profile['profile_id'] or request['adapter_digest']!=digest(profile) or not _recipe_allowed(request['recipe'],profile):
        raise RemoteError('REMOTE_NOT_AUTHORIZED')
    if request['store_binding']!=profile['store_binding']:raise RemoteError('REMOTE_STORE_FORBIDDEN')
    if request.get('limits') != profile.get('limits'):
        raise RemoteError('REMOTE_LIMITS_MISMATCH')
    if 'limits' in request and request['segment']['end_frame']-request['segment']['start_frame']>profile['group_limits']['max_frames']:
        raise RemoteError('REMOTE_SEGMENT_MAPPING')
    if request['schema_version'] in {'fsf_remote_request_v3','fsf_remote_request_v4'}:
        mode='experimental' if profile.get('allow_recipe_experiments') is True else None
        if request.get('execution_mode')!=mode:raise RemoteError('REMOTE_NOT_AUTHORIZED')
        frame_limit=profile['group_limits']['max_frames']
        if request['segment']['end_frame']-request['segment']['start_frame']>frame_limit:
            raise RemoteError('REMOTE_SEGMENT_MAPPING')
    for key,value in request['policy'].items():
        limit=profile['policy'][key]
        if isinstance(value,list):
            if not set(value)<=set(limit):raise RemoteError('REMOTE_NOT_AUTHORIZED')
        elif key!='gpu' and (type(value) is not int or value>limit):raise RemoteError('REMOTE_NOT_AUTHORIZED')
    authorize_gpu(request['recipe']['execution_requirements'],profile['gpu_limits'],new_submission=new_submission)
    return request


def prepare_request(definition,recipe,*,profile,store,inputs,wheel,segment,output):
    recipe=validate_recipe(recipe);profile=validate_profile(profile,store)
    if not profile['authorized'] or not _recipe_allowed(recipe,profile):raise RemoteError('REMOTE_NOT_AUTHORIZED')
    authorize_gpu(recipe['execution_requirements'],profile['gpu_limits'])
    if recipe['schema_version']=='fsf_remote_recipe_v4':
        from fsf.remote.verifiers import registry_entry
        model=recipe['execution_requirements']['model']
        registry_entry(model['verifier_id'],model['verifier_digest'])
    from fsf.remote.preflight import validate_definition
    from fsf.remote.extensions import project_recipe,validate_presence,is_v4
    validate_presence(recipe,inputs)
    validate_definition(definition,project_recipe(recipe,set(inputs)))
    if set(inputs)!=set(definition['inputs']):raise RemoteError('REMOTE_INPUTS')
    root=_root(output);references=[]
    for spec in recipe['inputs']:
        if spec['artifact_id'] not in inputs:continue
        identifier=spec['artifact_id'];ref=inputs[identifier]
        suffix=Path(ref['object_key']).suffix
        if not re.fullmatch(r'\.[a-z0-9]{1,8}',suffix):suffix='.bin'
        references.append({'artifact_id':identifier,'path':'inputs/'+identifier+suffix,'reference':ref})
    binding=digest({'parent':definition['parent'],'recipe':recipe['recipe_digest'],'inputs':references,'segment':segment})
    policy=copy.deepcopy(profile['policy']);policy['gpu']=recipe['execution_requirements']['render']['device']=='gpu'
    version='4' if is_v4(recipe) else ('3' if recipe['schema_version']=='fsf_remote_recipe_v3' or profile.get('allow_recipe_experiments') is True else '2')
    if 'limits' in profile:
        if version!='2':raise RemoteError('REMOTE_LIMITS_ROUTE')
        version='5'
        policy['deadline_seconds']=min(policy['deadline_seconds'],profile['limits']['seconds'])
    request={'schema_version':'fsf_remote_request_v'+version,'protocol_version':version,'fsf_version':__version__,
             'parent':definition['parent'],'profile_id':profile['profile_id'],'adapter_digest':digest(profile),
             'child':{'job_id':'child_'+binding[:24],'run_id':'run_'+binding[24:48],'attempt_id':definition['parent']['attempt_id'],'plan':child_plan(recipe)},
             'recipe':recipe,'parameters':definition['parameters'],'inputs':references,'policy':policy,
             'worker_core_sha256':worker_identity(),'worker_wheel':wheel,'video_condition':definition['video_condition'],
             'consistency_requirements':definition['consistency_requirements'],'expected_media_contract':definition['expected_media_contract'],
             'store_binding':profile['store_binding'],'segment':segment}
    if version=='5':
        request.update(limits=profile['limits'],limits_digest=digest(profile['limits']))
    if version in {'3','4'} and profile.get('allow_recipe_experiments') is True:
        request['execution_mode']='experimental'
    request=seal(request,'request_digest');check_authorization(request,profile,store)
    with tempfile.TemporaryDirectory(prefix='.prepare-wheel-',dir=root) as temporary:
        state=Path(temporary)
        package=state/'worker.whl'
        store.get(wheel,output=package,state_root=state)
        verify_worker_wheel(package,wheel,request['worker_core_sha256'])
    # The request is a small control object; input bytes are never embedded.
    path=root/(request['request_digest']+'.json')
    if path.exists():
        if read_json(path)!=request:raise RemoteError('REMOTE_INTENT_CONFLICT')
    else:write_json(path,request)
    return request


def run_worker(request,*,store,output_root,approved_recipe,local_runtime_network=False):
    request=validate_request(request,store)
    old_cancel=store.cancelled
    cancel_path=_root(output_root)/request['request_digest']/'cancel'
    store.cancelled=lambda:cancel_path.exists() or bool(old_cancel and old_cancel())
    from contextlib import nullcontext
    from fsf.remote.streaming import resource_scope
    scope=resource_scope(request['limits']) if 'limits' in request else nullcontext()
    try:
        with store.budget(time.monotonic()+request['policy']['deadline_seconds']), scope:
            try:
                return _run_worker(request,store=store,output_root=output_root,approved_recipe=approved_recipe,
                                   local_runtime_network=local_runtime_network)
            except BaseException as exc:
                key=request.get('request_digest','')
                if re.fullmatch('[0-9a-f]{64}',key):
                    directory=_root(output_root)/key;directory.mkdir(exist_ok=True)
                    cancelled=isinstance(exc,KeyboardInterrupt) or isinstance(exc,RemoteError) and exc.code=='REMOTE_CANCELLED'
                    write_json(directory/'worker-status-v2.json',{'request_digest':key,'status':'cancelled' if cancelled else 'failed'})
                raise
    finally:store.cancelled=old_cancel


def _run_worker(request,*,store,output_root,approved_recipe,local_runtime_network=False):
    request=validate_request(request,store)
    if request['recipe']['recipe_digest']!=approved_recipe:raise RemoteError('REMOTE_RECIPE_NOT_APPROVED')
    root=_root(output_root);key=request['request_digest'];directory=root/key
    # Keep GPU selection serialized on this worker root. CPU requests write
    # only into their own request directories and can run concurrently.
    lock_name='.v2-worker' if request['policy']['gpu'] else '.v2-worker-'+key
    with edit_lock(root/lock_name):
        directory.mkdir(exist_ok=True);_no_links(directory)
        receipt_path=directory/'result.json'
        if receipt_path.exists():
            result=read_json(receipt_path)
            validate_result(result,request,store)
            transfer=directory/'transfer';transfer.mkdir(exist_ok=True)
            store.put(receipt_path,artifact_id='result',key=request['store_binding']['output_prefix']+key+'/result.json',
                      role='data',media_type='application/json',state_root=transfer)
            write_json(directory/'worker-status-v2.json',{'request_digest':key,'status':result['status']})
            return result
        write_json(directory/'worker-status-v2.json',{'request_digest':key,'status':'running'})
        deadline=time.monotonic()+request['policy']['deadline_seconds']
        transfer=directory/'transfer';transfer.mkdir(exist_ok=True)
        runtime=directory/'runtime';runtime.mkdir(exist_ok=True)
        package=runtime/'worker.whl'
        store.get(request['worker_wheel'],output=package,state_root=transfer)
        verify_worker_wheel(package,request['worker_wheel'],request['worker_core_sha256'])
        inputs=directory/'inputs';inputs.mkdir(exist_ok=True)
        outputs=directory/'outputs';outputs.mkdir(exist_ok=True)
        for item in request['inputs']:
            store.get(item['reference'],output=safe_path(directory,item['path'],exists=False),state_root=transfer)
        recipe=request['recipe'];environment={'schema_version':'fsf_remote_environment_v2','python':__import__('platform').python_version(),
            'gpu_available':None,'gpu_render_verified':False,'probes':[]}
        if request.get('execution_mode')=='experimental':environment['experimental_execution']=True
        if 'limits' in request:environment['limits_digest']=request['limits_digest']
        journal_path=directory/'child-journal.json'
        journal=read_json(journal_path) if journal_path.exists() else seal({'schema_version':'fsf_remote_child_journal_v2','request_digest':key,'recipe_digest':recipe['recipe_digest'],'steps':{}},'journal_digest')
        if journal['request_digest']!=key or seal(journal,'journal_digest')['journal_digest']!=journal.get('journal_digest'):raise RemoteError('REMOTE_CHILD_JOURNAL')
        env={k:os.environ[k] for k in ('PATH','SystemRoot','WINDIR','TEMP','TMP') if k in os.environ}
        from fsf.remote.environment import install_environment,worker_credentials
        from fsf.remote.worker_network import authorized_settings, worker_network
        network_settings = authorized_settings(request, os.environ) if local_runtime_network else {}
        network_secrets = set()
        env.update(worker_credentials(recipe['environment']['credential_env_names'],
                                      request['policy']['credential_env_names'], source=os.environ))
        env['FSF_REMOTE_DEPTH']='1'
        from fsf.remote.gpu import gpu_runtime_environment
        env.update(gpu_runtime_environment())
        replacements={'python':sys.executable,'request':str(directory/'request.json')}
        for tool in ('blender','ffmpeg'):
            executable=shutil.which(tool)
            if executable:replacements[tool]=executable
        replacements.update({'param.'+k:str(v) for k,v in request['parameters'].items()})
        replacements.update({'input.'+i['artifact_id']:str(directory/i['path']) for i in request['inputs']})
        from fsf.remote.extensions import is_v4,write_bindings,step_arguments
        if is_v4(recipe):
            write_bindings(recipe,request,directory)
            replacements.update(input_manifest=str(directory/'input-bindings.json'),input_directory=str(inputs))
        for step in recipe['steps']:
            for spec in step['outputs']:replacements['output.'+spec['artifact_id']]=str(safe_path(outputs,spec['path'],exists=False))
        write_json(directory/'request.json',request)
        def run(args,installation=False,stdin_manifest=False,recipe_step=False):
            left=deadline-time.monotonic()
            if left<=0:raise RemoteError('REMOTE_DEADLINE_EXCEEDED')
            from fsf.remote.setup_paths import resolve_argv_token
            from fsf.remote.diagnostics import now,record
            started=now();clock=time.monotonic()
            from contextlib import ExitStack
            try:
                argv = None
                if installation and is_v4(recipe):
                    from fsf.remote.setup_paths import setup_argv
                    argv = setup_argv(args, directory, replacements)
                with ExitStack() as stack:
                    step_env = install_environment(env, request['policy']['credential_env_names']) if installation else env
                    if recipe_step and network_settings:
                        private = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='.worker-net-', dir=runtime)))
                        step_env, secrets = worker_network(env, network_settings, request['policy']['network_sources'], private)
                        network_secrets.update(secrets)
                        environment['worker_runtime_network'] = {
                            'status': 'configured', 'settings': sorted(network_settings),
                            'ca_sha256': sha(private/'worker-ca.pem') if 'SSL_CERT_FILE' in step_env else None,
                        }
                    stream = stack.enter_context((directory/'input-bindings.json').open('rb')) if stdin_manifest else None
                    result=run_safe_subprocess(argv if argv is not None else [
                        resolve_argv_token(a, replacements) for a in args
                    ],cwd=directory,env=step_env,
                        extra_tokens=['secret='+s for s in sorted(network_secrets)] if recipe_step and network_secrets else None,
                        stdin=stream,inherit_env=False,timeout_seconds=left,cancel_check=lambda:(directory/'cancel').exists(),output_limit_bytes=16*1024*1024)
            except BaseException as exc:
                from fsf.remote.diagnostics import safe_code
                code='REMOTE_CANCELLED' if isinstance(exc,KeyboardInterrupt) else safe_code(exc)
                if isinstance(exc,RuntimeError) and str(exc)=='PROCESS_OUTPUT_LIMIT':
                    code='REMOTE_INSTALL_OUTPUT_LIMIT' if installation else 'REMOTE_COMMAND_OUTPUT_LIMIT'
                evidence=record(directory,request_id=key,phase='install' if installation else 'execute',started_at=started,started_clock=clock,
                    operation_status='cancelled' if isinstance(exc,KeyboardInterrupt) else 'failed',code=code,
                    missing_reason='subprocess_result_not_observed')
                environment.setdefault('operation_reports',[]).append(read_json(directory/evidence['path']))
                if code in {'REMOTE_INSTALL_OUTPUT_LIMIT','REMOTE_COMMAND_OUTPUT_LIMIT'}:raise RemoteError(code) from None
                raise
            evidence=record(directory,request_id=key,phase='install' if installation else 'execute',started_at=started,started_clock=clock,
                   operation_status='failed' if result.returncode or result.timed_out else 'succeeded',result=result,env=env,
                   code='REMOTE_COMMAND_FAILED' if result.returncode else None)
            environment.setdefault('operation_reports',[]).append(read_json(directory/evidence['path']))
            if result.timed_out:raise RemoteError('REMOTE_DEADLINE_EXCEEDED')
            if result.returncode:
                from fsf.remote.diagnostics import safe_text
                codes=re.findall(r'\b[A-Z][A-Z0-9]{1,31}(?:_[A-Z0-9]{1,32}){1,6}\b',safe_text(result.stderr,env=env))
                environment.setdefault('command_failures',[]).append({'returncode':result.returncode,'codes':sorted(set(codes))})
                schedule_path=directory/'schedule/schedule-receipt.json'
                if schedule_path.is_file():
                    observed=read_json(schedule_path)
                    environment['schedule_diagnostic']={k:{field:v[field] for field in ('status','attempt','error_code') if field in v} for k,v in observed.get('tasks',{}).items()}
                if installation:
                    from fsf.remote.environment import installation_error
                    raise RemoteError(installation_error(result.stderr))
                raise RemoteError('REMOTE_COMMAND_FAILED')
            if directory_size_bytes(directory)>request['policy']['disk_mb']*1024*1024:raise RemoteError('REMOTE_DISK_LIMIT')
            return result
        artifacts=[];error=None;ack={}
        try:
            # Host capability failures also need a bound failed result. They
            # must not disappear as an opaque bootstrap subprocess failure.
            if recipe['environment']['os'] not in {'any',__import__('platform').system().lower()} or not environment['python'].startswith(recipe['environment']['python']):
                raise RemoteError('REMOTE_ENVIRONMENT_MISMATCH')
            if recipe['execution_requirements']['render']['device']=='gpu':
                environment['gpu_available']=cuda_inventory(min_vram_mb=recipe['execution_requirements']['render']['min_vram_mb'])
            if 'schedule_digest' in recipe['execution_requirements']:
                from fsf.remote.gpu_schedule import validate_schedule
                spec=next(i for i in request['inputs'] if i['artifact_id']=='gpu_schedule')
                schedule=validate_schedule(read_json(directory/spec['path']))
                if digest(schedule)!=recipe['execution_requirements']['schedule_digest'] or schedule['authorized_devices']!=recipe['execution_requirements']['render']['device_count']:
                    raise RemoteError('REMOTE_GPU_SCHEDULE_IDENTITY')
            for setup in recipe['environment']['setup']:
                if setup['source'] not in request['policy']['network_sources']:raise RemoteError('REMOTE_NETWORK_NOT_AUTHORIZED')
                run(setup['args'],True)
                if 'fsf.remote.environment' in setup['args']:
                    pinned=setup['args'][setup['args'].index('--digest')+1]
                    if not re.fullmatch('[0-9a-f]{64}',pinned):raise RemoteError('REMOTE_ENVIRONMENT_DIGEST')
                    receipt=read_json(safe_path(directory,'.prepared-tools/'+pinned+'/receipt.json'))
                    if seal(receipt,'receipt_digest')['receipt_digest']!=receipt.get('receipt_digest') or receipt.get('environment_digest')!=pinned:raise RemoteError('REMOTE_ENVIRONMENT_DIGEST')
                    environment.setdefault('prepared_tools',[]).append({'environment_digest':pinned,'receipt_digest':receipt['receipt_digest'],'tools':receipt['tools']})
            for probe in recipe['environment']['probes']:
                result=run([probe['program'],*probe['args']])
                if not re.search(probe['pattern'],result.stdout):raise RemoteError('REMOTE_ENVIRONMENT_MISMATCH')
                environment['probes'].append({'probe_digest':digest(probe),'matched':True})
            for model in recipe['environment']['models']:
                if sha(safe_path(directory,model['path']))!=model['sha256']:raise RemoteError('REMOTE_MODEL_INTEGRITY')
            for step in recipe['steps']:
                sid=step['step_id'];prior=journal['steps'].get(sid)
                if prior:
                    if prior['status']!='completed' or prior['step_digest']!=digest(step):raise RemoteError('REMOTE_EXECUTION_UNKNOWN')
                    for item in prior['outputs']:
                        if sha(safe_path(outputs,item['path']))!=item['sha256']:raise RemoteError('REMOTE_OUTPUT_CHANGED')
                    continue
                journal['steps'][sid]={'status':'running','step_digest':digest(step)}
                journal=seal(journal,'journal_digest');write_json(journal_path,journal)
                args,stdin_manifest=step_arguments(recipe,step,request) if is_v4(recipe) else (step['args'],False)
                run(args,stdin_manifest=stdin_manifest,recipe_step=True)
                observed=[]
                for spec in step['outputs']:
                    path=safe_path(outputs,spec['path'])
                    from fsf.remote.contracts import reject_credential_bytes
                    reject_credential_bytes(path,[*network_secrets, *(env.get(name) for name in recipe['environment']['credential_env_names'])])
                    observed.append({'path':spec['path'],'sha256':sha(path),'size_bytes':path.stat().st_size})
                journal['steps'][sid]={'status':'completed','step_digest':digest(step),'outputs':observed}
                journal=seal(journal,'journal_digest');write_json(journal_path,journal)
            for item in request['inputs']:
                if sha(directory/item['path'])!=item['reference']['sha256']:raise RemoteError('REMOTE_INPUT_INTEGRITY')
            for step in recipe['steps']:
                for spec in step['outputs']:
                    path=safe_path(outputs,spec['path'])
                    if 'limits' in request and path.stat().st_size>request['limits']['output_bytes']:
                        raise RemoteError('REMOTE_SIZE_LIMIT')
                    ref=store.put(path,artifact_id=spec['artifact_id'],key=request['store_binding']['output_prefix']+key+'/outputs/'+spec['path'],
                        role=spec['role'],media_type=spec['media_type'],state_root=transfer)
                    artifacts.append({'artifact_id':spec['artifact_id'],'reference':ref})
            # GPU availability alone is never certified actual GPU execution.
            if is_v4(recipe):
                from fsf.remote.verifiers import verify
                environment['extension_execution']=verify(outputs,request,environment['gpu_available'])
                environment['extension_verification_level']='observed'
            elif recipe['schema_version']=='fsf_remote_recipe_v3':
                from fsf.remote.model_evidence import verify_model_receipt
                environment['model_execution']=verify_model_receipt(outputs,request,environment['gpu_available'])
                environment['model_execution_verified']=environment['model_execution']['schema_version']=='fsf_model_execution_receipt_v1'
            elif request['policy']['gpu'] and 'schedule_digest' not in recipe['execution_requirements']:
                from fsf.runtime.blender import verify_bundle
                candidates=list(outputs.rglob('receipt.json'))
                verified=False
                from fsf.remote.bundle import unpack
                for step in recipe['steps']:
                    for spec in step['outputs']:
                        path=safe_path(outputs,spec['path'])
                        if zipfile.is_zipfile(path):
                            inspection=Path(tempfile.mkdtemp(prefix='.gpu-inspect-',dir=directory))
                            unpack(path,inspection)
                            if (inspection/'receipt.json').exists():candidates.append(inspection/'receipt.json')
                for candidate in candidates:
                    manifest=verify_bundle(candidate.parent)
                    if (manifest['schema_version']=='fsf_blender_manifest_v2' and manifest['execution_evidence']['device']=='GPU'
                            and manifest['render_profile']==recipe['execution_requirements']['render']
                            and manifest['encode_profile']==recipe['execution_requirements']['encode']
                            and manifest['clock']==request['segment']['clock']
                            and sorted({f['scene_frame'] for f in manifest['frame_mapping']})==list(range(request['segment']['start_frame'],request['segment']['end_frame']))):
                        verified=True
                if not verified:raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
                environment['gpu_render_verified']=True
            if 'schedule_digest' in recipe['execution_requirements']:
                from fsf.remote.gpu_batch import verify_gpu_batch
                batches=[safe_path(outputs,s['path']) for step in recipe['steps'] for s in step['outputs'] if s['artifact_id']=='gpu_batch']
                if len(batches)!=1:raise RemoteError('REMOTE_OUTPUTS')
                environment['gpu_schedule']=verify_gpu_batch(batches[0],request,schedule,directory)
                environment['gpu_render_verified']=True
            if request['video_condition'] or request['consistency_requirements']:
                if not recipe['acknowledgement_output']:raise RemoteError('REMOTE_ACK_OUTPUT')
                ack=read_json(safe_path(outputs,recipe['acknowledgement_output']))
        except KeyboardInterrupt:error='REMOTE_CANCELLED'
        except Exception as exc:
            error=exc.code if isinstance(exc,RemoteError) else 'REMOTE_WORKER_FAILED'
            if isinstance(exc, RemoteError) and exc.diagnostic:
                environment['verification_failure'] = {'code': error, **exc.diagnostic}
        write_json(directory/'environment.json',environment)
        journal=seal(journal,'journal_digest');write_json(journal_path,journal)
        for artifact_id,name in (('environment','environment.json'),('child_journal','child-journal.json')):
            ref=store.put(directory/name,artifact_id=artifact_id,key=request['store_binding']['output_prefix']+key+'/evidence/'+name,
                          role='data',media_type='application/json',state_root=transfer)
            artifacts.append({'artifact_id':artifact_id,'reference':ref})
        result=seal({'schema_version':'fsf_remote_result_v2','request_digest':key,'recipe_digest':recipe['recipe_digest'],
            'worker_core_sha256':worker_identity(),'parent':request['parent'],'child':request['child'],'segment':request['segment'],
            'status':'cancelled' if error=='REMOTE_CANCELLED' else ('failed' if error else 'completed'),'error_code':error,
            'artifacts':artifacts,'environment_digest':digest(environment),'child_journal_sha256':sha(journal_path),
            'condition_acknowledgement':ack.get('condition_acknowledgement'),
            'consistency_acknowledgement':ack.get('consistency_acknowledgement'),
            'motion_review':'not_reviewed'},'result_digest')
        shape(result,'fsf_remote_result_v2');write_json(receipt_path,result)
        store.put(receipt_path,artifact_id='result',key=request['store_binding']['output_prefix']+key+'/result.json',
                  role='data',media_type='application/json',state_root=transfer)
        write_json(directory/'worker-status-v2.json',{'request_digest':key,'status':result['status']})
        return result


def validate_result(result,request,store):
    shape(result,'fsf_remote_result_v2')
    if seal(result,'result_digest')['result_digest']!=result['result_digest']:raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
    for key in ('request_digest','parent','child','segment','worker_core_sha256'):
        if result[key]!=request[key]:raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
    if result['recipe_digest']!=request['recipe']['recipe_digest']:raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
    identifiers=set()
    total=0
    expected={spec['artifact_id']:{**spec,'path':'outputs/'+spec['path']} for step in request['recipe']['steps'] for spec in step['outputs']}
    expected.update({name:{'path':'evidence/'+path,'role':'data','media_type':'application/json'} for name,path in [('environment','environment.json'),('child_journal','child-journal.json')]})
    for item in result['artifacts']:
        ref=item['reference'];validate_reference(ref,store.profile)
        if item['artifact_id'] in identifiers or ref['artifact_id']!=item['artifact_id'] or not ref['object_key'].startswith(request['store_binding']['output_prefix']+request['request_digest']+'/'):
            raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
        identifiers.add(item['artifact_id'])
        total+=ref['size_bytes']
        spec=expected.get(item['artifact_id'])
        if not spec or any(ref[k]!=spec[k] for k in ('role','media_type')) or ref['object_key']!=request['store_binding']['output_prefix']+request['request_digest']+'/'+spec['path']:
            raise RemoteError('REMOTE_OUTPUTS')
    if result['status']=='completed' and (identifiers!=set(expected) or result['error_code'] is not None):raise RemoteError('REMOTE_OUTPUTS')
    if total>store.profile['max_total_bytes']:raise RemoteError('REMOTE_SIZE_LIMIT')
    if 'limits' in request and sum(item['reference']['size_bytes'] for item in result['artifacts']
            if item['artifact_id'] in {spec['artifact_id'] for step in request['recipe']['steps'] for spec in step['outputs']})>request['limits']['output_bytes']:
        raise RemoteError('REMOTE_SIZE_LIMIT')
    return result


def discover_result(request,store):
    key=request['store_binding']['output_prefix']+request['request_digest']+'/result.json'
    head=store._head(key,time.monotonic()+store.profile['deadline_seconds'])
    ref={'artifact_id':'result','store_id':store.profile['store_id'],'object_key':key,'version_id':head.get('VersionId'),
         'sha256':head.get('Metadata',{}).get('sha256'),'size_bytes':head.get('ContentLength'),'role':'data','media_type':'application/json'}
    validate_reference(ref,store.profile)
    if ref['size_bytes']>512*1024:raise RemoteError('REMOTE_SIZE_LIMIT')
    return ref


def collect_diagnostics(request, *, store, directory):
    """Retrieve bound failure evidence without accepting media or releasing cost."""
    validate_request(request,store,require_installed_worker=False)
    from fsf.remote.diagnostics import safe_text
    with tempfile.TemporaryDirectory(prefix='.diagnostics-',dir=directory) as temporary:
        root=Path(temporary)
        ref=discover_result(request,store)
        store.get(ref,output=root/'result.json',state_root=root)
        result=validate_result(read_json(root/'result.json'),request,store)
        matches=[a['reference'] for a in result['artifacts'] if a['artifact_id']=='environment']
        if len(matches)!=1:raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
        store.get(matches[0],output=root/'environment.json',state_root=root)
        environment=read_json(root/'environment.json')
        if digest(environment)!=result['environment_digest']:raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
        reports=environment.get('operation_reports',[])
        if not isinstance(reports,list) or len(reports)>128:raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
        safe=[]
        for report in reports:
            if (not isinstance(report,dict) or report.get('request_id')!=request['request_digest']
                    or seal(report,'report_digest')!=report):raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
            safe.append({'phase':safe_text(report.get('phase',''),limit=64),
                         'safe_code':safe_text(report.get('safe_code',''),limit=128),
                         'timing':report.get('timing'),
                         'stdout_tail':safe_text(report.get('stdout_tail','')),
                         'stderr_tail':safe_text(report.get('stderr_tail',''))})
        verification = environment.get('verification_failure')
        if verification is not None:
            if not isinstance(verification, dict) or verification.get('code') != result['error_code']:
                raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
            safe.append({'phase': 'verify', 'safe_code': safe_text(result['error_code'], limit=128),
                         'timing': None, 'stdout_tail': '',
                         'stderr_tail': safe_text(json.dumps(verification, ensure_ascii=True))})
        value=seal({'schema_version':'rc11_diagnostics_collection_v1','request_digest':request['request_digest'],
                    'source_result_digest':result['result_digest'],'media_accepted':False,
                    'reports':safe},'diagnostics_digest')
        target=directory/('diagnostics-'+result['result_digest']+'.json')
        if target.exists():
            if read_json(target)!=value:raise RemoteError('REMOTE_RESULT_CONFLICT')
        else:write_json(target,value)
        return {'path':target.name,'diagnostics_digest':value['diagnostics_digest'],'media_accepted':False}


def collect_result(request,*,store,directory,recovery=False):
    if 'limits' in request:validate_request(request,store,require_installed_worker=False)
    directory=_root(directory);state=directory/'transfer';state.mkdir(exist_ok=True)
    scratch=Path(tempfile.mkdtemp(prefix='.v2-collect-',dir=directory))
    try:
        ref=discover_result(request,store)
        store.get(ref,output=scratch/'result.json',state_root=state)
        result=validate_result(read_json(scratch/'result.json'),request,store)
        if result['status']!='completed':raise RemoteError('REMOTE_JOB_NOT_COMPLETED')
        declared={spec['artifact_id']:spec for step in request['recipe']['steps'] for spec in step['outputs']}
        for item in result['artifacts']:
            identifier=item['artifact_id'];artifact=item['reference']
            relative={'environment':'environment.json','child_journal':'child-journal.json'}.get(identifier)
            if relative is None:relative='outputs/'+declared[identifier]['path']
            target=safe_path(scratch,relative,exists=False)
            store.get(artifact,output=target,state_root=state)
            if artifact['role']=='video':
                from fsf.conformance.media import evaluate_media_file
                report,_=evaluate_media_file(target,expected_contract=request['expected_media_contract'])
                if report.get('evaluation_status')!='conforms':raise RemoteError('REMOTE_QC_FAILED')
        environment=read_json(scratch/'environment.json');journal=read_json(scratch/'child-journal.json')
        if 'limits' in request and environment.get('limits_digest')!=request['limits_digest']:
            raise RemoteError('REMOTE_LIMITS_MISMATCH')
        if request.get('execution_mode')=='experimental' and environment.get('experimental_execution') is not True:
            raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
        if digest(environment)!=result['environment_digest'] or sha(scratch/'child-journal.json')!=result['child_journal_sha256']:
            raise RemoteError('REMOTE_ENVIRONMENT_INTEGRITY')
        shape(journal,'fsf_remote_child_journal_v2')
        if journal['request_digest']!=request['request_digest'] or journal['recipe_digest']!=request['recipe']['recipe_digest'] or seal(journal,'journal_digest')['journal_digest']!=journal['journal_digest']:
            raise RemoteError('REMOTE_CHILD_JOURNAL')
        if set(journal['steps'])!={s['step_id'] for s in request['recipe']['steps']}:raise RemoteError('REMOTE_CHILD_JOURNAL')
        for step in request['recipe']['steps']:
            record=journal['steps'][step['step_id']]
            if record['status']!='completed' or record['step_digest']!=digest(step):raise RemoteError('REMOTE_CHILD_JOURNAL')
            actual=[{'path':spec['path'],'sha256':sha(scratch/'outputs'/spec['path']),'size_bytes':(scratch/'outputs'/spec['path']).stat().st_size} for spec in step['outputs']]
            if record['outputs']!=actual:raise RemoteError('REMOTE_CHILD_JOURNAL')
        if request['recipe']['schema_version']=='fsf_remote_recipe_v4':
            from fsf.remote.verifiers import verify
            actual=verify(scratch/'outputs',request,environment.get('gpu_available',[]))
            if environment.get('extension_verification_level')!='observed' or environment.get('extension_execution')!=actual:
                raise RemoteError('REMOTE_MODEL_EVIDENCE')
        elif request['recipe']['schema_version']=='fsf_remote_recipe_v3':
            from fsf.remote.model_evidence import verify_model_receipt
            actual=verify_model_receipt(scratch/'outputs',request,environment.get('gpu_available',[]))
            measured=actual['schema_version']=='fsf_model_execution_receipt_v1'
            if environment.get('model_execution_verified') is not measured or environment.get('model_execution')!=actual:
                raise RemoteError('REMOTE_MODEL_EVIDENCE')
        elif request['policy']['gpu'] and environment.get('gpu_render_verified') is not True:raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
        if 'schedule_digest' in request['recipe']['execution_requirements']:
            from fsf.remote.gpu_batch import verify_gpu_batch
            spec=next(i for i in request['inputs'] if i['artifact_id']=='gpu_schedule')
            source=scratch/'schedule.json';store.get(spec['reference'],output=source,state_root=state)
            batch=declared.get('gpu_batch')
            if batch is None:raise RemoteError('REMOTE_OUTPUTS')
            verify_gpu_batch(scratch/'outputs'/batch['path'],request,read_json(source),scratch)
        if request['video_condition']:
            from fsf.runtime.blender import validate_condition_ack
            validate_condition_ack(request['video_condition'],request['recipe']['condition_capability'],result['condition_acknowledgement'])
        if request['consistency_requirements']:
            from fsf.runtime.handoff import build_workorder,ingest_workorder_result
            parent=request['parent'];spec=next(iter(declared.values()));target='outputs/'+spec['path']
            work=build_workorder(job_id=parent['job_id'],run_id=parent['run_id'],step_id=parent['step_id'],attempt_id=parent['attempt_id'],
                tool=request['recipe']['steps'][0]['tool'],plan_digest=parent['plan_digest'],inputs_digest=parent['inputs_digest'],
                target_artifact=target,task_payload={},consistency_requirements=request['consistency_requirements'])
            projection={k:work[k] for k in ('job_id','run_id','step_id','attempt_id','workorder_id','plan_digest','inputs_digest')}
            projection.update(schema_version='fsf_workorder_result_v1',status='completed',artifact_path=target,artifact_sha256=sha(scratch/target),consistency_acknowledgement=result['consistency_acknowledgement'])
            write_json(scratch/'.ack.json',projection)
            ingest_workorder_result(scratch/'.ack.json',work,scratch);(scratch/'.ack.json').unlink()
        destination=directory/('recovered' if recovery else 'accepted')
        if destination.exists():
            if read_json(destination/'result.json')!=result:raise RemoteError('REMOTE_RESULT_CONFLICT')
            # Every fetched byte was reverified above, including on reuse.
        else:os.replace(scratch,destination)
        return result
    finally:
        if scratch.exists():shutil.rmtree(scratch)
