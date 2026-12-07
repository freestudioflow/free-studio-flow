"""Isolated r15 receipt inspection; never a current execution verifier."""
import hashlib
import math
from pathlib import Path
import re
import zipfile

from fsf.core.asset_library import _no_links, _path_parts
from fsf.core.edit_store import read_json
from fsf.remote.contracts import RemoteError, seal, sha
from fsf.remote.voice_receipt import verify_pcm

FIELDS = {'schema_version', 'worker', 'model_id', 'revision', 'precision', 'lock_digest',
          'request_digest', 'config', 'prompt_voice', 'load_time_s', 'peak_vram_mb',
          'peak_vram_note', 'wall_time_s', 'output', 'lines', 'receipt_digest'}


def revalidate_r15(receipt_path, *, wav_path=None, zip_path=None, zip_sha256=None,
                   original_request=None, verifier_id=None, verifier_digest=None, registry=None):
    path = Path(receipt_path).absolute()
    _no_links(path)
    original_bytes = sha(path)
    value = read_json(path)
    if (not isinstance(value, dict) or set(value) != FIELDS
            or value['schema_version'] != 'fsf_s2_voice_receipt_v1'
            or any(not isinstance(value[k], str) or not re.fullmatch('[0-9a-f]{64}', value[k])
                   for k in ('receipt_digest', 'request_digest', 'lock_digest'))
            or seal(value, 'receipt_digest') != value):
        raise RemoteError('REMOTE_HISTORICAL_VOICE_RECEIPT')
    output = value['output']
    if (not isinstance(output, dict) or set(output) !=
            {'name','sha256','size_bytes','sample_rate','channels','frames','duration_s'}
            or len(_path_parts(output['name'])) != 1
            or not re.fullmatch('[0-9a-f]{64}', str(output['sha256']))
            or any(type(output[k]) is not int or output[k] <= 0
                   for k in ('size_bytes','sample_rate','channels','frames'))
            or type(output['duration_s']) not in (int, float)
            or not math.isfinite(output['duration_s'])
            or abs(output['duration_s'] - output['frames']/output['sample_rate']) > 0.001):
        raise RemoteError('REMOTE_HISTORICAL_VOICE_RECEIPT')
    available = {'receipt': original_bytes}
    missing = []
    checks = {'receipt_fields_and_seal': True, 'wav_pcm': None, 'zip_sha256': None, 'original_verifier': None}
    if wav_path is None:
        missing.append('MISS-017')
    else:
        wav = Path(wav_path).absolute()
        _no_links(wav)
        verify_pcm(wav, {**output, 'sample_count': output['frames']})
        available['wav'] = output['sha256']
        checks['wav_pcm'] = True
    if zip_path is None:
        if zip_sha256 is not None:
            raise RemoteError('REMOTE_HISTORICAL_VOICE_RECEIPT')
        missing.append('MISS-018')
    else:
        archive = Path(zip_path).absolute()
        _no_links(archive)
        if not re.fullmatch('[0-9a-f]{64}', zip_sha256 or '') or sha(archive) != zip_sha256:
            raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
        try:
            with zipfile.ZipFile(archive) as bundle:
                matches = [info for info in bundle.infolist()
                           if info.filename in {output['name'], 'audio__'+output['name']}]
                if len(matches) != 1 or matches[0].file_size != output['size_bytes']:
                    raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
                with bundle.open(matches[0]) as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != output['sha256']:
                        raise RemoteError('REMOTE_ARTIFACT_INTEGRITY')
        except (OSError, RuntimeError, zipfile.BadZipFile):
            raise RemoteError('REMOTE_ARTIFACT_INTEGRITY') from None
        available['zip'] = zip_sha256
        checks['zip_sha256'] = True
    if any(item is not None for item in (original_request, verifier_id, verifier_digest, registry)):
        if missing or not all((original_request, verifier_id, verifier_digest)):
            raise RemoteError('REMOTE_HISTORICAL_VOICE_RECEIPT')
        request = read_json(original_request)
        if (not isinstance(request, dict) or seal(request, 'request_digest') != request
                or request['request_digest'] != value['request_digest']):
            raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
        from fsf.remote.verifiers import registry_entry, _run_verifier
        entry = registry_entry(verifier_id, verifier_digest, registry=registry)
        if value['schema_version'] not in entry['receipt_versions'] or wav.name != output['name']:
            raise RemoteError('REMOTE_VERIFIER_UNTRUSTED')
        _run_verifier(entry, wav.parent, request, value)
        checks['original_verifier'] = True
    if sha(path) != original_bytes:
        raise RemoteError('REMOTE_ARTIFACT_IDENTITY')
    qualification = ('historical_revalidated' if checks['original_verifier'] else
                     'partial_artifact_check' if len(available) > 1 else 'structure_only')
    return seal({'schema_version': 'fsf_historical_voice_revalidation_v1',
                 'original_receipt_digest': value['receipt_digest'], 'original_verifier_digest': verifier_digest,
                 'available_artifacts': available, 'missing_ids': missing, 'checks': checks,
                 'qualification': qualification, 'new_generation_dispatches': 0}, 'revalidation_digest')
