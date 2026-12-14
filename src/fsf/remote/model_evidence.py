"""Typed neural GPU evidence, distinct from Cycles render or semantic approval."""
import math
import re

from fsf.core.edit_store import read_json
from fsf.remote.contracts import RemoteError,digest,seal,sha,safe_path


def begin_cuda_measurement(torch,device=0):
    """Initialize the allocator before resetting its counters on lazy/offloaded models.

    A warm-up allocation is not evidence of model execution. Positive model
    calls, CUDA events, immutable weights and output bytes remain mandatory.
    """
    if type(device) is not int or not 0<=device<16 or not torch.cuda.is_available():
        raise RemoteError('REMOTE_GPU_UNAVAILABLE')
    warmup=torch.empty(1,dtype=torch.float32,device=f'cuda:{device}')
    del warmup
    torch.cuda.synchronize(device)
    torch.cuda.reset_peak_memory_stats(device)


def validate_model_lock(requirements):
    model=requirements['model']
    if digest(model['lock']) != model['lock_digest']:
        raise RemoteError('REMOTE_MODEL_INTEGRITY')
    from fsf.core.asset_library import _path_parts
    for name in model['lock']['files']:
        _path_parts(name)
    _path_parts(model['receipt_path'])


def verify_observed_frame_count(expected, observed):
    """Retain the two counts when a worker detects a shortened delivery."""
    if type(expected) is not int or expected <= 0 or type(observed) is not int or observed < 0:
        raise RemoteError('REMOTE_FRAME_SEQUENCE', diagnostic={'check': 'frame_count_type'})
    if expected != observed:
        raise RemoteError('REMOTE_FRAME_SEQUENCE', diagnostic={
            'check': 'frame_count', 'expected': expected, 'observed': observed})


def verify_model_receipt(outputs,request,visible):
    requirements=request['recipe']['execution_requirements']
    validate_model_lock(requirements)
    spec=requirements['model']
    value=read_json(safe_path(outputs,spec['receipt_path']))
    if not isinstance(value, dict):
        raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic={'check': 'receipt_object'})
    observed=value.get('schema_version')=='fsf_model_execution_receipt_v2'
    fields={'schema_version','request_digest','lock_digest','observed_files','devices','precision',
            'model_calls','cuda_event_ms','started_ns','finished_ns','peak_allocated_bytes','outputs','receipt_digest'}
    if observed:
        fields=(fields-{'cuda_event_ms'})|{'runtime','runtime_metrics','verification_level'}
        if (request.get('execution_mode')!='experimental' or value.get('verification_level')!='observed'
                or not isinstance(value.get('runtime'),str) or not value['runtime']
                or not isinstance(value.get('runtime_metrics'),dict)):
            raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic={'check': 'observed_runtime'})
    checks = (
        ('receipt_fields', set(value) == fields),
        ('receipt_version', value.get('schema_version') in ('fsf_model_execution_receipt_v1','fsf_model_execution_receipt_v2')),
        ('receipt_digest', seal(value,'receipt_digest') == value),
        ('request_digest', value.get('request_digest') == request['request_digest']),
        ('lock_digest', value.get('lock_digest') == spec['lock_digest']),
        ('precision', value.get('precision') == spec['lock']['precision']),
    )
    for check, passed in checks:
        if not passed:
            raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic={'check': check})
    expected_files = spec['lock']['files']
    observed_files = value['observed_files']
    if observed_files != expected_files:
        details = {'check': 'weight_inventory', 'expected_count': len(expected_files)}
        if isinstance(observed_files, dict):
            details['observed_count'] = len(observed_files)
            for name, expected in sorted(expected_files.items()):
                observed_hash = observed_files.get(name)
                if observed_hash != expected:
                    details.update(artifact=name, expected_sha256=expected,
                                   observed_sha256=observed_hash if isinstance(observed_hash, str)
                                   and re.fullmatch(r'[0-9a-f]{64}', observed_hash) else None)
                    break
            else:
                extra = observed_files.keys() - expected_files.keys()
                details['unexpected_count'] = len(extra)
                media_fields = {'frames', 'fps', 'width', 'height', 'sample_rate', 'sample_count', 'channels'}
                if extra & media_fields:
                    details['unexpected_media_fields'] = sorted(extra & media_fields)
        raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic=details)
    devices=value['devices']
    if (not isinstance(devices,list) or any(not isinstance(d, str) for d in devices)
            or len(devices)!=requirements['render']['device_count']
            or len(set(devices))!=len(devices) or not set(devices)<={d['uuid'] for d in visible}):
        raise RemoteError('REMOTE_GPU_DEVICE_MISMATCH', diagnostic={'check': 'device_inventory',
                          'expected_count': requirements['render']['device_count'],
                          'observed_count': len(devices) if isinstance(devices, list) else None})
    if (any(type(value[k]) is not int for k in ('model_calls','started_ns','finished_ns','peak_allocated_bytes'))
            or value['model_calls']<1 or not 0<value['started_ns']<value['finished_ns']
            or value['peak_allocated_bytes']<1):
        raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic={'check': 'execution_counters',
                          **{k: value[k] for k in ('model_calls','started_ns','finished_ns','peak_allocated_bytes')
                             if type(value[k]) is int}})
    if not observed and (isinstance(value['cuda_event_ms'],bool) or not isinstance(value['cuda_event_ms'],(int,float))
            or not math.isfinite(value['cuda_event_ms']) or value['cuda_event_ms']<=0):
        raise RemoteError('REMOTE_MODEL_EVIDENCE', diagnostic={'check': 'cuda_event_ms'})
    declared={s['path'] for step in request['recipe']['steps'] for s in step['outputs']}
    if (spec['receipt_path'] not in declared or not isinstance(value['outputs'], dict)
            or set(value['outputs'])!=declared-{spec['receipt_path']}):
        raise RemoteError('REMOTE_OUTPUTS')
    for name,expected in value['outputs'].items():
        path = safe_path(outputs, name)
        observed_hash = sha(path)
        if observed_hash != expected:
            raise RemoteError('REMOTE_ARTIFACT_INTEGRITY', diagnostic={
                'check': 'output_digest', 'artifact': name, 'observed_sha256': observed_hash,
                'expected_sha256': expected if isinstance(expected, str)
                and re.fullmatch(r'[0-9a-f]{64}', expected) else None,
                'observed_size_bytes': path.stat().st_size})
    return value
