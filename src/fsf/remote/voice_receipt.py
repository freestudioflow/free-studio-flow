"""Re-decode a locked PCM voice receipt before invoking the operator's verifier."""
import wave
from fsf.core.edit_store import read_json

from fsf.remote.artifacts import shape
from fsf.remote.contracts import RemoteError, digest, safe_path, seal, sha


def verify_voice(outputs, request, receipt):
    shape(receipt, 'fsf_voice_receipt_v1')
    recipe = request['recipe']
    requirements = recipe['execution_requirements']
    model = requirements['model']
    lock = model['lock']
    if (requirements['render']['device'] != 'cpu'
            or seal(receipt, 'receipt_digest') != receipt or receipt['request_digest'] != request['request_digest']
            or digest(lock) != model['lock_digest'] or receipt['lock_digest'] != model['lock_digest']
            or receipt['weights_sha256'] != lock['source']['content_sha256']
            or receipt['dtype'] != {c['id']: c['compute_dtype'] for c in lock['components']}):
        raise RemoteError('REMOTE_MODEL_EVIDENCE')
    from fsf.remote.extensions import verify_capability
    verify_capability(recipe, receipt['capability_digest'])
    wav = receipt['wav']
    sidecars = receipt['sidecars']
    declared = {item['path'] for step in recipe['steps'] for item in step['outputs']} - {model['receipt_path']}
    if (set(sidecars) | {wav['path']} != declared or wav['path'] in sidecars
            or receipt['config_path'] not in sidecars or receipt['tool_lock_path'] not in sidecars
            or receipt['config_path'] == receipt['tool_lock_path']
            or sidecars[receipt['tool_lock_path']] != lock['runtime']['environment_digest']
            or receipt['outputs'] != {**sidecars, wav['path']: wav['sha256']}):
        raise RemoteError('REMOTE_OUTPUTS')
    for name, expected in sidecars.items():
        if sha(safe_path(outputs, name)) != expected:
            raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
    verify_pcm(safe_path(outputs, wav['path']), wav)


def verify_pcm(path, wav):
    if path.stat().st_size != wav['size_bytes'] or sha(path) != wav['sha256']:
        raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
    try:
        with wave.open(str(path), 'rb') as stream:
            channels, width = stream.getnchannels(), stream.getsampwidth()
            if (stream.getframerate(), channels, stream.getnframes()) != (
                    wav['sample_rate'], wav['channels'], wav['sample_count']):
                raise RemoteError('REMOTE_VOICE_CLOCK', diagnostic={
                    'check': 'pcm_header', 'artifact': wav['path'],
                    'expected': {k: wav[k] for k in ('sample_rate', 'channels', 'sample_count')},
                    'observed': {'sample_rate': stream.getframerate(), 'channels': channels,
                                 'sample_count': stream.getnframes()}})
            decoded = 0
            while block := stream.readframes(65536):
                decoded += len(block)
            if decoded != wav['sample_count'] * channels * width:
                raise RemoteError('REMOTE_VOICE_CLOCK', diagnostic={
                    'check': 'pcm_decode', 'artifact': wav['path'], 'observed_bytes': decoded,
                    'expected_bytes': wav['sample_count'] * channels * width})
    except (EOFError, OSError, wave.Error):
        raise RemoteError('REMOTE_VOICE_CLOCK') from None


def gpu_artifacts(receipt):
    return [receipt['config'], receipt['tool_lock'], *receipt['sidecars'],
            receipt['runtime_evidence']['report'], receipt['wav']]


def verify_gpu_voice(outputs, request, receipt, visible):
    shape(receipt, 'fsf_gpu_voice_receipt_v1')
    recipe = request['recipe']
    model = recipe['execution_requirements']['model']
    render = recipe['execution_requirements']['render']
    lock = model['lock']
    expected_dtype = {c['id']: c['compute_dtype'] for c in lock['components']}
    if (recipe.get('schema_version') != 'fsf_remote_recipe_v4' or not request['policy']['gpu']
            or render['device'] != 'gpu' or seal(receipt, 'receipt_digest') != receipt
            or receipt['request_digest'] != request['request_digest']
            or receipt['attempt_id'] != request['parent']['attempt_id']
            or digest(lock) != model['lock_digest'] or receipt['model_lock_digest'] != model['lock_digest']
            or receipt['weights_sha256'] != lock['source']['content_sha256']
            or receipt['verifier_digest'] != model['verifier_digest']
            or receipt['compute_dtype'] != expected_dtype
            or any(d.get('status') != 'known' or not d.get('value') for d in expected_dtype.values())):
        raise RemoteError('REMOTE_MODEL_EVIDENCE')
    from fsf.remote.extensions import verify_capability
    verify_capability(recipe, receipt['capability_digest'])
    device = receipt['device']
    inventory = {digest({'uuid': item['uuid']}): item['name'] for item in visible or []}
    if (device['count'] != render['device_count'] or len(device['selected']) != device['count']
            or any(inventory.get(key) != device['model'] for key in device['selected'])):
        raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH')
    items = gpu_artifacts(receipt)
    paths = [item['path'] for item in items]
    declared = {item['path'] for step in recipe['steps'] for item in step['outputs']} - {model['receipt_path']}
    if (len({name.casefold() for name in paths}) != len(paths) or set(paths) != declared
            or receipt['tool_lock']['sha256'] != lock['runtime']['environment_digest']):
        raise RemoteError('REMOTE_OUTPUTS')
    for item in items:
        path = safe_path(outputs, item['path'])
        if path.stat().st_size != item['size_bytes'] or sha(path) != item['sha256']:
            raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
    evidence = receipt['runtime_evidence']
    worker_sha = request['worker_core_sha256']
    if evidence['worker_core_sha256'] != worker_sha:
        raise RemoteError('REMOTE_MODEL_EVIDENCE')
    report = read_json(safe_path(outputs, evidence['report']['path']))
    if report != {'request_digest': request['request_digest'], 'attempt_id': receipt['attempt_id'],
                  'worker_core_sha256': worker_sha, 'phase': 'inference', 'device': device,
                  'peak_vram_bytes': evidence['peak_vram_bytes'], 'missing_reason': evidence['missing_reason']}:
        raise RemoteError('REMOTE_MODEL_EVIDENCE')
    verify_pcm(safe_path(outputs, receipt['wav']['path']), receipt['wav'])
