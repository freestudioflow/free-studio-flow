"""R14-1 local proxy/CA and historical voice contract tests."""
import hashlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import shutil
import ssl
import subprocess
import sys
import threading
from types import SimpleNamespace
import wave
import zipfile

import pytest

from fsf.remote.contracts import RemoteError, digest, seal, sha, write_json
from fsf.remote.historical_voice import revalidate_r15
from fsf.remote.worker_network import authorized_settings, worker_network


def test_historical_voice_revalidation_is_separate_and_preserves_original(tmp_path):
    wav = tmp_path/'voice.wav'
    with wave.open(str(wav), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b'\x00\x00'*320)
    request = seal({'fixture':'historical'},'request_digest')
    receipt = seal(dict(schema_version='fsf_s2_voice_receipt_v1',worker='fixture',
        model_id='fixture',revision='fixture',precision='float32',lock_digest='a'*64,
        request_digest=request['request_digest'],config={},prompt_voice={},load_time_s=1,
        peak_vram_mb=0,peak_vram_note='fixture',wall_time_s=2,lines=[],
        output=dict(name=wav.name,sha256=sha(wav),size_bytes=wav.stat().st_size,
                    sample_rate=16000,channels=1,frames=320,duration_s=0.02)), 'receipt_digest')
    path = tmp_path/'receipt.json'
    write_json(path, receipt)
    original = path.read_bytes()
    partial = revalidate_r15(path)
    assert partial['qualification'] == 'structure_only' and partial['missing_ids'] == ['MISS-017','MISS-018']
    assert partial['new_generation_dispatches'] == 0
    deposited = revalidate_r15(path,wav_path=wav)
    assert deposited['qualification'] == 'partial_artifact_check' and deposited['checks']['wav_pcm']
    archive = tmp_path/'output.zip'
    with zipfile.ZipFile(archive,'w') as container:
        container.write(wav,'audio__'+wav.name)
    deposited = revalidate_r15(path,wav_path=wav,zip_path=archive,zip_sha256=sha(archive))
    assert deposited['qualification'] == 'partial_artifact_check' and deposited['checks']['zip_sha256']
    assert path.read_bytes() == original
    with pytest.raises(RemoteError,match='REMOTE_ARTIFACT_INTEGRITY'):
        revalidate_r15(path,zip_path=archive,zip_sha256='0'*64)
    with pytest.raises(RemoteError,match='REMOTE_HISTORICAL_VOICE_RECEIPT'):
        revalidate_r15(path,verifier_id='untrusted')
    cli = subprocess.run([sys.executable,'-m','fsf.cli','remote','revalidate-r15',str(path)],
                         capture_output=True,text=True,check=True)
    assert json.loads(cli.stdout)['result']==partial
    req = tmp_path/'request.json'
    write_json(req, request)
    verifier = tmp_path/'verifier.py'
    verifier.write_text("import json,sys\nr=json.load(sys.stdin)['receipt']\n"
                        "print(json.dumps(dict(accepted=True,receipt_digest=r['receipt_digest'])))\n")
    entry = dict(id='historic.fixture',command=[sys.executable,str(verifier)],code_path=str(verifier),
                 code_sha256=sha(verifier),program_sha256=sha(sys.executable),timeout_seconds=10,
                 receipt_versions=['fsf_s2_voice_receipt_v1'])
    registry = tmp_path/'registry.json'
    write_json(registry,dict(schema_version='rc11_verifier_registry_v1',authorized=True,entries=[entry]))
    bound = dict(wav_path=wav,zip_path=archive,zip_sha256=sha(archive),original_request=req,
                 verifier_id=entry['id'],verifier_digest=digest(entry),registry=registry)
    assert revalidate_r15(path,**bound)['qualification'] == 'historical_revalidated'
    verifier.write_text('raise SystemExit(1)')
    with pytest.raises(RemoteError,match='REMOTE_VERIFIER_UNTRUSTED'):
        revalidate_r15(path,**bound)


def test_network_settings_require_v4_policy_and_validate_aliases(tmp_path):
    source = {'FSF_REMOTE_WORKER_HTTPS_PROXY':'http://fixture-user:fixture%21pass@127.0.0.1:9',
              'FSF_REMOTE_WORKER_HTTP_PROXY':'http://127.0.0.1:8'}
    request = {'recipe':{'schema_version':'fsf_remote_recipe_v4'},
               'policy':{'credential_env_names':['FSF_REMOTE_WORKER_HTTPS_PROXY']}}
    settings = authorized_settings(request,source)
    assert set(settings) == {'FSF_REMOTE_WORKER_HTTPS_PROXY'}
    env, secrets = worker_network({'http_proxy':'stale','ssl_cert_dir':'stale'},settings,[],tmp_path)
    assert 'http_proxy' not in env and 'ssl_cert_dir' not in env
    assert 'fixture!pass' in secrets and 'fixture-user' in secrets
    request['recipe']['schema_version']='fsf_remote_recipe_v2'
    assert not authorized_settings(request,source)
    for invalid in ('ftp://127.0.0.1:9','http://127.0.0.1:bad','http://127.0.0.1:9/path','a\nb'):
        with pytest.raises(RemoteError,match='REMOTE_WORKER_NETWORK_INVALID'):
            worker_network({}, {'FSF_REMOTE_WORKER_HTTPS_PROXY':invalid}, [], tmp_path)


def test_local_spawner_forwards_only_authorized_names(tmp_path, monkeypatch):
    from fsf.remote.v2_transports import V2Adapter
    import fsf.remote.v2_transports as transport
    adapter = object.__new__(V2Adapter)
    adapter.profile = {'transport':'local','settings':{'python':sys.executable,'worker_root':str(tmp_path/'worker')}}
    adapter.store_config = str(tmp_path/'store.json')
    children = []
    monkeypatch.setattr(transport.subprocess,'Popen',lambda argv, **kw:
        children.append((argv,kw['env'])) or SimpleNamespace(pid=17))
    monkeypatch.setenv('FSF_REMOTE_WORKER_HTTPS_PROXY','http://127.0.0.1:9')
    monkeypatch.setenv('FSF_REMOTE_WORKER_HTTP_PROXY','http://127.0.0.1:8')
    monkeypatch.setenv('HTTPS_PROXY','http://127.0.0.1:7')
    request = dict(request_digest='a'*64,recipe=dict(schema_version='fsf_remote_recipe_v4',
        recipe_digest='b'*64,environment={'credential_env_names':[]}),
        policy={'credential_env_names':['FSF_REMOTE_WORKER_HTTPS_PROXY']})
    adapter.submit(request,None,tmp_path)
    argv, env = children.pop()
    assert '--local-runtime-network' in argv
    assert env['FSF_REMOTE_WORKER_HTTPS_PROXY']=='http://127.0.0.1:9'
    assert 'FSF_REMOTE_WORKER_HTTP_PROXY' not in env and 'HTTPS_PROXY' not in env
    assert all('127.0.0.1' not in arg for arg in argv)
    request['recipe']['schema_version']='fsf_remote_recipe_v2'
    adapter.submit(request,None,tmp_path)
    argv,env = children.pop()
    assert '--local-runtime-network' not in argv and not any(k.startswith('FSF_REMOTE_WORKER_') for k in env)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length','10')
        self.end_headers()
        self.wfile.write(b'fixture-ok')

    def log_message(self, *args):
        pass


@pytest.mark.parametrize('client', ['requests', 'curl'])
def test_pinned_ca_and_dummy_proxy(tmp_path, client):
    pytest.importorskip('cryptography')
    if client == 'requests':
        pytest.importorskip('requests')
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    curl = shutil.which('curl')
    if client == 'curl' and not curl:
        pytest.skip('curl unavailable')
    key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'127.0.0.1')])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(days=1))
                   .not_valid_after(now+timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
                   .sign(key,hashes.SHA256()))
    ca,key_path = tmp_path/'fixture-ca.pem',tmp_path/'fixture-key.pem'
    ca.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca,key_path)
    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as tls, ThreadingHTTPServer(('127.0.0.1',0),Handler) as proxy:
        tls.socket = ctx.wrap_socket(tls.socket,server_side=True)
        threads = [threading.Thread(target=server.serve_forever,daemon=True) for server in (tls,proxy)]
        for thread in threads:
            thread.start()
        try:
            import os
            base = {name:os.environ[name] for name in ('PATH','SYSTEMROOT','WINDIR','TMP','TEMP') if name in os.environ}
            tls_url=f'https://127.0.0.1:{tls.server_port}'
            code='import requests,sys; print(requests.get(sys.argv[1],timeout=4).text)'
            command = [sys.executable,'-c',code] if client == 'requests' else [curl,'-fsS']
            pinned={'FSF_REMOTE_WORKER_CA_BUNDLE':str(ca),'FSF_REMOTE_WORKER_NO_PROXY':'127.0.0.1'}
            env,_ = worker_network(base,pinned,['worker-ca-sha256:'+hashlib.sha256(ca.read_bytes()).hexdigest()],tmp_path)
            def run(command, settings, ok=True):
                result=subprocess.run(command,env=settings,capture_output=True,timeout=10)
                assert (result.returncode==0) is ok, result.stderr
                if ok:
                    assert b'fixture-ok' in result.stdout
            ca_args = ['--cacert',env['CURL_CA_BUNDLE']] if client == 'curl' else []
            run([*command,*ca_args,tls_url],env)
            run([*command,tls_url],base,False)
            proxy_env,_=worker_network(base,{'FSF_REMOTE_WORKER_HTTP_PROXY':f'http://127.0.0.1:{proxy.server_port}'},[],tmp_path)
            run([*command,'http://fixture.invalid/resource'],proxy_env)
        finally:
            for server,thread in zip((tls,proxy),threads,strict=True):
                server.shutdown()
                thread.join()
