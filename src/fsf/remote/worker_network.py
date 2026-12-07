"""Explicit host settings for local v2 recipe subprocesses."""
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from fsf.core.asset_library import _no_links
from fsf.remote.contracts import RemoteError

PROXY_NAMES = ('HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY')
CA_NAMES = ('SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE')
CA_SOURCE = 'FSF_REMOTE_WORKER_CA_BUNDLE'
SOURCES = frozenset({*('FSF_REMOTE_WORKER_' + name for name in PROXY_NAMES), CA_SOURCE})
ALIASES = frozenset({*PROXY_NAMES, *CA_NAMES, 'ALL_PROXY', 'SSL_CERT_DIR'})


def authorized_settings(request, source):
    if request['recipe'].get('schema_version') != 'fsf_remote_recipe_v4':
        return {}
    authorized = set(request['policy']['credential_env_names'])
    return {name: source[name] for name in SOURCES & authorized if name in source}


def worker_network(base, settings, network_sources, directory):
    env = {name: value for name, value in base.items() if name.upper() not in ALIASES | SOURCES}
    secret_values = set()
    for name, value in settings.items():
        if not value or len(value) > 4096 or re.search(r'[\x00-\x20\x7f]', value) and name != CA_SOURCE:
            raise RemoteError('REMOTE_WORKER_NETWORK_INVALID')
        secret_values.add(value)
        if name == CA_SOURCE:
            try:
                path = Path(value)
                if not path.is_absolute() or not path.is_file() or re.search(r'[\x00-\x1f\x7f]', value):
                    raise ValueError()
                _no_links(path)
                with path.open('rb') as stream:
                    data = stream.read(4*1024*1024+1)
                pin = hashlib.sha256(data).hexdigest()
                if not data or len(data) > 4*1024*1024 or 'worker-ca-sha256:' + pin not in network_sources:
                    raise ValueError()
                target = directory / 'worker-ca.pem'
                with target.open('xb') as stream:
                    stream.write(data)
            except (OSError, ValueError):
                raise RemoteError('REMOTE_WORKER_CA_INVALID') from None
            secret_values.add(str(target))
            env.update(dict.fromkeys(CA_NAMES, str(target)))
        else:
            alias = name.removeprefix('FSF_REMOTE_WORKER_')
            if alias != 'NO_PROXY':
                try:
                    parsed = urlsplit(value)
                    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                            or parsed.path not in {'', '/'} or parsed.query or parsed.fragment
                            or parsed.port == 0):
                        raise ValueError()
                except ValueError:
                    raise RemoteError('REMOTE_WORKER_NETWORK_INVALID') from None
                for part in (parsed.username, parsed.password):
                    if part:
                        secret_values.update((part, unquote(part)))
            env[alias] = value
            if os.name != 'nt':
                env[alias.lower()] = value
    return env, secret_values
