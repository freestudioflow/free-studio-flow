"""Native transport retains the v2 evidence gates without host cloud secrets."""
import copy
import json
from pathlib import Path
import pytest
import sys
from types import SimpleNamespace
from zipfile import ZipFile
from fsf import __version__
from fsf.remote.artifacts import ArtifactStore,store_public_identity
from fsf.remote.contracts import RemoteError,seal
from fsf.remote.v2 import prepare_request,run_worker,collect_result
from fsf.remote.kaggle_native import prepare,export_outputs,import_outputs
from test_remote_v2 import case,remote_wheel

def config(root):
    return {'schema_version':'fsf_kaggle_native_store_v1','store_id':'native_test','authorized':True,'root':str(root),
        'read_prefixes':['jobs/'],'write_prefixes':['jobs/'],'max_artifact_bytes':64*1024*1024,
        'max_total_bytes':64*1024*1024,'deadline_seconds':300,'max_inline_notebook_bytes':1048576}


def test_native_gpu_does_not_require_unrelated_secret_binding(native,monkeypatch):
    from fsf.remote.v2_dispatch import submit
    root,store,profile,old=native
    monkeypatch.setenv('FSF_REMOTE_GPU','1')
    recipe=copy.deepcopy(old['recipe'])
    recipe['execution_requirements']['render'].update(device='gpu',backend='cuda',device_count=1,min_vram_mb=1)
    recipe=seal(recipe,'recipe_digest')
    profile.update(transport='kaggle',settings={'accelerator':'SYNTHETIC_AUTHORIZED_SHAPE'},approved_recipes=[recipe['recipe_digest']])
    profile['policy']['gpu']=True
    profile['gpu_limits']={'allowed':True,'backends':['cuda'],'max_devices':1,'max_vram_mb':24576}
    definition={k:old[k] for k in ('parent','parameters','video_condition','consistency_requirements','expected_media_contract')}
    definition['inputs']={}
    request=prepare_request(definition,recipe,profile=profile,store=store,inputs={},wheel=old['worker_wheel'],segment=old['segment'],output=root/'prepared')
    calls=[]
    class Reached(Exception):pass
    class Adapter:
        def prepare(self,*args):
            calls.append('native_prepare');raise Reached()
        def submit(self,*args):pytest.fail('No provider submission permitted by this test')
    with pytest.raises(Reached):
        submit(request,profile=profile,store=store,state_root=root/'state',store_config='unused',adapter=Adapter())
    assert calls==['native_prepare']

@pytest.fixture
def native(case,remote_wheel,request,monkeypatch):
    root,_,_,profile,old=case
    if getattr(request, 'param', None) == 'inline':
        # These tests exercise inline transport policy, not an installable worker.
        # Keep the payload small independently of the release wheel's size.
        from fsf.remote import v2

        remote_wheel = root / f'free_studio_flow-{__version__}-py3-none-any.whl'
        with ZipFile(remote_wheel, 'w') as archive:
            archive.writestr('fsf/__init__.py', '# Inline transport fixture\n')
            archive.writestr(f'free_studio_flow-{__version__}.dist-info/METADATA',
                             f'Name: free-studio-flow\nVersion: {__version__}\n')
        identity = v2.wheel_identity(remote_wheel)
        monkeypatch.setattr(v2, 'worker_identity', lambda: identity)
    store=ArtifactStore(config(root/'native'))
    profile=copy.deepcopy(profile)
    profile['store_binding'].update(store_id=store.profile['store_id'],config_digest=store_public_identity(store.profile))
    wheel=store.put(remote_wheel,artifact_id='worker_wheel',key='jobs/inputs/'+remote_wheel.name,role='worker_wheel',media_type='application/zip',state_root=root)
    definition={k:old[k] for k in ('parent','parameters','video_condition','consistency_requirements','expected_media_contract')};definition['inputs']={}
    request=prepare_request(definition,old['recipe'],profile=profile,store=store,inputs={},wheel=wheel,segment=old['segment'],output=root/'prepared')
    return root,store,profile,request

def test_native_real_cpu_roundtrip_no_credential_manager(native,monkeypatch):
    root,store,profile,request=native
    monkeypatch.setattr('fsf.remote.artifacts._client',lambda p:pytest.fail('external storage client used'))
    result=run_worker(request,store=store,output_root=root/'worker',approved_recipe=request['recipe']['recipe_digest'])
    bundle=root/'native-result.zip';export_outputs(request,store,bundle)
    receiver=ArtifactStore({**store.profile,'root':str(root/'receiver')})
    imported=import_outputs(request,receiver,bundle)
    assert imported==result
    collected=collect_result(request,store=receiver,directory=root/'accepted')
    assert collected['status']=='completed'
    assert json.loads((root/'accepted/accepted/outputs/result.json').read_text())['square']==49
    assert collected['motion_review']=='not_reviewed'

@pytest.mark.parametrize('native', ['inline'], indirect=True)
def test_native_notebook_has_no_secret_binding_and_binds_gpu(native):
    root,store,_,request=native
    doc=prepare(request,store,root/'prepared')
    code=''.join(doc['cells'][0]['source'])
    assert 'UserSecretsClient' not in code and 'get_secret' not in code
    assert doc['metadata']['kaggle']['isGpuEnabled'] is False
    assert store_public_identity(store.profile)==store_public_identity({**store.profile,'root':'another-host'})

def test_native_overlimit_rejected_before_submission(native):
    root,store,_,request=native
    store.profile['max_inline_notebook_bytes']=1024
    with pytest.raises(RemoteError,match='REMOTE_KAGGLE_NATIVE_INPUT_TOO_LARGE'):prepare(request,store,root/'prepared')

def test_native_corrupt_bytes_and_version_fail_closed(native):
    root,store,_,request=native
    ref=request['worker_wheel'];changed={**ref,'version_id':'latest'}
    with pytest.raises(RemoteError):store.get(changed,output=root/'bad',state_root=root)
    store._path(ref).write_bytes(b'corrupt')
    with pytest.raises(RemoteError,match='REMOTE_ARTIFACT_INTEGRITY'):store.get(ref,output=root/'bad',state_root=root)

@pytest.mark.parametrize('field,value',[('object_key','../escape'),('store_id','another'),('version_id','b'*64)])
def test_native_reference_identity_not_basename_or_hash_only(native,field,value):
    root,store,_,request=native
    ref={**request['worker_wheel'],field:value}
    with pytest.raises(RemoteError):store.get(ref,output=root/'bad',state_root=root)

@pytest.mark.parametrize('native', ['inline'], indirect=True)
def test_native_api_submission_and_tamper_guard(native,monkeypatch):
    from fsf.remote.kaggle_native import call
    root,store,profile,request=native
    profile=copy.deepcopy(profile);profile['transport']='kaggle'
    profile['settings']={'accelerator':'NvidiaTeslaT4','owner_env':'SYNTHETIC_KAGGLE_OWNER'}
    store_path=root/'native.json';store_path.write_text(json.dumps(store.profile))
    calls=[]
    class API:
        config_values={'username':'synthetic-owner'}
        def authenticate(self):pass
        def kernels_push(self,path,**kwargs):
            meta=json.loads((Path(path)/'kernel-metadata.json').read_text())
            calls.append((meta,kwargs))
            return SimpleNamespace(error=False,version_number=1)
    monkeypatch.setitem(sys.modules,'kaggle.api.kaggle_api_extended',SimpleNamespace(KaggleApi=API))
    value={'operation':'prepare','request':request,'profile':profile,'directory':str(root/'prepared'),'store_config':str(store_path)}
    assert call(value)['data_plane']=='kaggle_native_v1'
    value['operation']='submit'
    good=(root/'prepared/worker.ipynb').read_bytes()
    (root/'prepared/worker.ipynb').write_text('{}')
    with pytest.raises(RemoteError,match='REMOTE_KAGGLE_POLICY'):call(value)
    assert calls==[]
    (root/'prepared/worker.ipynb').write_bytes(good)
    assert call(value)['version']==1
    assert calls[0][0]['is_private'] is True and calls[0][0]['enable_gpu'] is False
    assert calls[0][1]['acc'] is None

def test_native_result_extra_file_rejected_atomically(native):
    import zipfile
    root,store,_,request=native
    run_worker(request,store=store,output_root=root/'worker',approved_recipe=request['recipe']['recipe_digest'])
    bundle=root/'native-result.zip';export_outputs(request,store,bundle)
    with zipfile.ZipFile(bundle,'a') as archive:archive.writestr('unexpected.json','{}')
    receiver=ArtifactStore({**store.profile,'root':str(root/'receiver')})
    with pytest.raises(RemoteError,match='REMOTE_ARCHIVE'):import_outputs(request,receiver,bundle)
    assert not (receiver.root/'references').exists()

def test_native_ssh_uses_existing_disk_and_scp(native):
    from fsf.remote.native_ssh import NativeSsh
    root,store,_,request=native
    config_path=root/'native.json';config_path.write_text(json.dumps(store.profile))
    calls=[]
    class SSH:
        settings={'remote_root':'/workspace/fsf','python':'python3','host_alias':'approved-worker'}
        def prepare(self,*args):calls.append(('prepare',))
        def _ssh(self,args):calls.append(('ssh',args));return 'launched'
        def _scp(self,source,target):calls.append(('scp',str(source),str(target)))
    adapter=NativeSsh(SSH(),str(config_path))
    adapter.prepare(request,root/'prepared')
    result=adapter.submit(request,root/'prepared')
    assert result['data_plane']=='ssh_native_v1'
    transfers=[v for v in calls if v[0]=='scp']
    assert len(transfers)==2 and all('/workspace/fsf/native-' in v[2] for v in transfers)
    launcher=(root/'prepared/native-launch.py').read_text()
    assert 'WORK_ROOT' in launcher and 'RESULT_OUT' in launcher

@pytest.mark.parametrize('native', ['inline'], indirect=True)
def test_existing_native_notebook_is_bound_to_exact_new_version(native,monkeypatch):
    from fsf.remote.kaggle_native import call
    from fsf.remote import kaggle_v2_api as gateway
    root,store,profile,request=native
    profile=copy.deepcopy(profile);profile['transport']='kaggle'
    profile['settings']={'accelerator':'NvidiaTeslaT4','native_notebook':'fsf-existing-test'}
    store_path=root/'native.json';store_path.write_text(json.dumps(store.profile))
    saved=SimpleNamespace(metadata=SimpleNamespace(is_private=True,current_version_number=4,id=42),blob=SimpleNamespace(source='{}'))
    calls=[]
    class API:
        config_values={'username':'synthetic-owner'}
        def authenticate(self):pass
        def kernels_push(self,path,**kwargs):
            calls.append(json.loads((Path(path)/'kernel-metadata.json').read_text()))
            saved.metadata.current_version_number=5
            saved.blob.source=(Path(path)/'worker.ipynb').read_text()
            return SimpleNamespace(error=False,version_number=5)
    monkeypatch.setitem(sys.modules,'kaggle.api.kaggle_api_extended',SimpleNamespace(KaggleApi=API))
    monkeypatch.setattr(gateway,'_saved',lambda *args:saved)
    monkeypatch.setattr(gateway,'_version_status',lambda *args:SimpleNamespace(status=SimpleNamespace(name='COMPLETE')))
    value={'operation':'prepare','request':request,'profile':profile,'directory':str(root/'prepared'),'store_config':str(store_path)}
    call(value);value['operation']='submit';remote=call(value)
    assert remote['version']==5 and calls[0]['id_no']==42
    assert calls[0]['id']=='synthetic-owner/fsf-existing-test'
    with pytest.raises(RemoteError,match='REMOTE_KAGGLE_VERSION_AMBIGUOUS'):call(value)
    value.update(operation='status',remote=remote)
    assert call(value)['status']=='completed'
    saved.metadata.current_version_number=6
    with pytest.raises(RemoteError,match='REMOTE_KAGGLE_VERSION_AMBIGUOUS'):call(value)

def test_oversize_native_input_uses_private_dataset(native,monkeypatch):
    import base64,shutil
    from fsf.remote.contracts import sha
    from fsf.remote.kaggle_native import call,external_notebook,notebook,notebook_bytes,prepare
    root,store,profile,request=native
    profile=copy.deepcopy(profile);profile['transport']='kaggle'
    profile['settings']={'accelerator':'NvidiaTeslaT4','owner_env':'SYNTHETIC_KAGGLE_OWNER'}
    inline_cap=store.profile['max_inline_notebook_bytes']
    store.profile['max_inline_notebook_bytes']=1024
    directory=root/'external';directory.mkdir()
    with pytest.raises(RemoteError,match='REMOTE_KAGGLE_NATIVE_INPUT_TOO_LARGE'):prepare(request,store,directory)
    bundle=directory/'native-input.zip'
    slug='fsf-native-'+request['request_digest'][:20]
    inline=notebook_bytes(notebook(request,bundle))
    external=notebook_bytes(external_notebook(request,sha(bundle),slug))
    assert external<inline
    limit=min(inline-1, inline_cap)
    assert 1024<=limit and external<=limit<inline
    store.profile['max_inline_notebook_bytes']=limit
    shutil.rmtree(directory);directory.mkdir()
    store_path=root/'native.json';store_path.write_text(json.dumps(store.profile))
    published={}
    class API:
        config_values={'username':'synthetic-owner'}
        def authenticate(self):pass
        def dataset_status(self,dataset,format=None):
            if 'ref' not in published:
                error=RuntimeError('absent')
                error.response=SimpleNamespace(status_code=403)
                raise error
            return 'ready'
        def dataset_create_new(self,folder,public=False,quiet=True,convert_to_csv=True,dir_mode='skip',ignore_patterns=None):
            assert public is False and convert_to_csv is False
            metadata=json.loads((Path(folder)/'dataset-metadata.json').read_text())
            assert metadata['licenses']==[{'name':'other'}]
            assert 'retains its existing ownership and license' in metadata['description']
            published['ref']=True;published['folder']=folder
            return SimpleNamespace(error=None)
        def dataset_metadata(self,dataset,path):
            Path(path).mkdir(parents=True,exist_ok=True)
            (Path(path)/'dataset-metadata.json').write_text(json.dumps({'isPrivate':True}),encoding='utf-8')
        def dataset_list_files(self,dataset):
            return SimpleNamespace(files=[SimpleNamespace(name='payload.bin',
                                                           total_bytes=bundle.stat().st_size)])
    monkeypatch.setitem(sys.modules,'kaggle.api.kaggle_api_extended',SimpleNamespace(KaggleApi=API))
    monkeypatch.setenv('SYNTHETIC_KAGGLE_OWNER','synthetic-owner')
    value={'operation':'prepare','request':request,'profile':profile,'directory':str(directory),'store_config':str(store_path)}
    assert call(value)['data_plane']=='kaggle_native_v1'
    text=(directory/'worker.ipynb').read_text(encoding='utf-8')
    assert base64.b64encode(bundle.read_bytes()).decode()[:80] not in text
    assert '**/'+slug+'/payload.bin' in text and 'REMOTE_KAGGLE_MOUNT_NOT_FOUND' in text and 'REMOTE_KAGGLE_MOUNT_NOT_UNIQUE' in text and 'import base64' in text and 'synthetic-owner' not in text
    meta=json.loads((directory/'kernel-metadata.json').read_text(encoding='utf-8'))
    assert meta['dataset_sources']==['synthetic-owner/'+slug] and meta['is_private'] is True
    assert published['folder']
    assert call(value)['input_transport']=='private_dataset'


def test_external_notebook_mounts_nested_private_dataset(tmp_path):
    import hashlib
    from fsf.remote.kaggle_native import external_notebook

    slug = 'sealed-synthetic-request'
    payload = b'fixture payload'
    mount = tmp_path/'input'
    nested = mount/'datasets'/'owner'/slug
    nested.mkdir(parents=True)
    (nested/'payload.bin').write_bytes(payload)
    staged = tmp_path/'staged.zip'
    request = {'policy': {'gpu': False, 'deadline_seconds': 30}}
    notebook = external_notebook(request, hashlib.sha256(payload).hexdigest(), slug)
    body = ''.join(notebook['cells'][0]['source']).split('exec(compile',1)[0]
    body = body.replace('"/kaggle/input"', repr(str(mount))).replace(
        "'/tmp/fsf-native-input.zip'", repr(str(staged)))
    exec(body, {})
    assert staged.read_bytes() == payload
    duplicate = mount/slug
    duplicate.mkdir()
    (duplicate/'payload.bin').write_bytes(payload)
    with pytest.raises(SystemExit) as failure:
        exec(body, {})
    assert failure.value.code == 2


def test_dataset_denial_after_create_keeps_marker_and_never_recreates(tmp_path, monkeypatch):
    from requests import HTTPError, Response
    from fsf.remote.kaggle_native import publish_private_dataset

    bundle=tmp_path/'payload.zip'
    bundle.write_bytes(b'payload')
    calls=[]
    monkeypatch.setattr('fsf.remote.kaggle_native.time.sleep',lambda seconds: None)

    class API:
        def dataset_status(self, ref):
            response=Response()
            response.status_code=403
            raise HTTPError(response=response)

        def dataset_create_new(self, folder, **kwargs):
            assert kwargs['public'] is False
            calls.append('create')
            return SimpleNamespace(error=None)

    for _ in range(2):
        with pytest.raises(RemoteError, match='REMOTE_KAGGLE_DATASET_READY') as error:
            publish_private_dataset(API(),'fixture-owner/private-fixture',bundle,tmp_path)
        assert error.value.diagnostic=={'phase':'status_after_create','http_status':403}
    assert calls==['create']


def test_legacy_notebook_spills_oversize_bundle_before_kernel_submission(tmp_path, monkeypatch):
    from fsf.remote import kaggle_api, kaggle_native

    class API:
        config_values={'username':'fixture-owner'}

        def authenticate(self):
            pass

    calls=[]
    monkeypatch.setitem(sys.modules,'kaggle.api.kaggle_api_extended',SimpleNamespace(KaggleApi=API))
    monkeypatch.setenv('FSF_TEST_KAGGLE_OWNER','fixture-owner')
    monkeypatch.setattr(kaggle_native,'publish_private_dataset',
                        lambda api, ref, bundle, directory: calls.append((ref, bundle.stat().st_size)))
    (tmp_path/'request.zip').write_bytes(b'x'*800000)
    (tmp_path/'request.json').write_text(json.dumps({'recipe':{'recipe_digest':'a'*64}}))
    result=kaggle_api.call({'operation':'prepare','request_digest':'c'*64,'directory':str(tmp_path),
                            'settings':{'owner_env':'FSF_TEST_KAGGLE_OWNER'},'deadline_seconds':60})
    assert result['input_transport']=='private_dataset'
    assert result['notebook_bytes']==(tmp_path/'worker.ipynb').stat().st_size
    assert result['notebook_bytes']<=result['inline_limit_bytes']<result['inline_notebook_bytes']
    meta=json.loads((tmp_path/'kernel-metadata.json').read_text())
    assert meta['is_private'] and meta['dataset_sources']==[calls[0][0]]
