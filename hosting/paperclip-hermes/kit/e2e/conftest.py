"""The disposable stack and the helpers that test_containers.py and soak_backup_cycles.py share."""
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from unittest.mock import patch

import pytest
import yaml

SOURCE = Path(__file__).resolve().parents[1]
REPO = SOURCE.parents[2]


def run(*args, **kwargs):
    if str(args[0]) == 'git' and 'env' not in kwargs:
        kwargs['env'] = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        kwargs['env'].update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    return subprocess.run(list(map(str,args)), check=True, capture_output=True, text=True, **kwargs).stdout.strip()


def load(kit):
    spec=importlib.util.spec_from_file_location('e2e_control', kit/'kit-control.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def installation():
    # Restore's root-owned-parent contract deliberately excludes /tmp.
    with tempfile.TemporaryDirectory(prefix='sf-kit-e2e-',dir='/root') as directory:
        root=Path(directory)
        old=root/'previous'
        shutil.copytree(SOURCE,old)
        # A local auth boundary for the TLS client regression; no Hermes API call.
        caddyfile = old / 'Caddyfile'
        caddyfile.write_text(caddyfile.read_text().replace('https://caddy {',
                             'https://caddy {\n\trespond /health/detailed 401'))
        run('git','init',old)
        author=run('git','-C',REPO,'log','-1','--format=%an%n%ae').splitlines()
        env={**{key: value for key, value in os.environ.items() if not key.startswith('GIT_')},
             'GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1','GIT_AUTHOR_NAME':author[0],'GIT_AUTHOR_EMAIL':author[1],
             'GIT_COMMITTER_NAME':author[0],'GIT_COMMITTER_EMAIL':author[1]}
        run('git','-C',old,'add','.')
        run('git','-C',old,'commit','-m','test: previous kit fixture',env=env)
        previous=run('git','-C',old,'rev-parse','HEAD')
        candidate=root/'candidate'
        run('git','clone','--no-hardlinks',old,candidate)
        # A real code/config delta: restoring under this commit must fail its
        # byte comparison, whereas the original commit succeeds.
        with (candidate/'Caddyfile').open('a') as stream:
            stream.write('\n# Candidate release fixture.\n')
        config = yaml.safe_load((candidate / 'compose.yaml').read_text())
        config['volumes']['candidate_only'] = {}
        config['services']['candidate_writer'] = {
            'image': config['services']['postgres']['image'],
            'entrypoint': ['/bin/sh', '-c'],
            'command': ['while true; do echo candidate >> /shared/candidate-writes; sleep 0.1; done'],
            'volumes': ['paperclip:/shared'], 'network_mode': 'none',
        }
        config['services']['caddy']['volumes'].append('candidate_only:/candidate-only')
        (candidate / 'compose.yaml').write_text(yaml.safe_dump(config))
        run('git','-C',candidate,'add','Caddyfile','compose.yaml')
        run('git','-C',candidate,'commit','-m','test: candidate kit fixture',env=env)
        candidate_sha=run('git','-C',candidate,'rev-parse','HEAD')
        (root/'installation').mkdir()
        control=load(old)
        r=control.r
        (old/'.secrets').mkdir(mode=0o700)
        (old/'.secrets/compose.env').write_text('COMPOSE_PROFILES=paperclip\nTAILSCALE_HOSTNAME=fixture.example.ts.net\nFIXTURE_REPOSITORY=fixture-owner/fixture\nHERMES_MODEL=fixture-model\n')
        (old/'.secrets/compose.env').chmod(0o600)
        with patch.object(control,'KIT',old):
            control.prepare_config()
        for name in ('github-token','sandbox_ed25519','sandbox_ed25519.pub'):
            control.atomic_secret(old/'.secrets'/name,secrets.token_hex(32).encode())
        compose=r.Compose(old,'paperclip-hermes')
        with patch.object(r,'STATE_DIR',root/'state'),patch.object(control,'STATE',root/'state'),patch.object(control,'ROLLBACK_ROOT',root/'rollback'):
            try:
                compose('up','-d','--wait','--wait-timeout','300')
                compose('exec','-T','postgres','psql','-U','paperclip','-d','paperclip','-c',
                        "CREATE TABLE wp3_sentinel (value text); INSERT INTO wp3_sentinel VALUES ('previous');")
                yield root,old,candidate,previous,candidate_sha,control,compose
            finally:
                for name in ('paperclip-hermes','sf-e2e-restored','sf-e2e-wrong'):
                    with patch.object(compose,'name',name):
                        try:
                            compose('down','--volumes','--remove-orphans')
                        except r.RecoveryError:
                            pass
                # The previous Compose file cannot remove the candidate-only volume.
                for project in ('paperclip-hermes', 'sf-e2e-restored', 'sf-e2e-wrong'):
                    candidate_volume = project + '_candidate_only'
                    if run('docker', 'volume', 'ls', '--quiet', '--filter', 'name=^' + candidate_volume + '$'):
                        run('docker', 'volume', 'rm', candidate_volume)


def sentinel(compose):
    return compose('exec','-T','postgres','psql','-XAt','-U','paperclip','-d','paperclip','-c','SELECT value FROM wp3_sentinel').strip()


def container_status(compose):
    raw = compose('ps', '--format', 'json').strip()
    # Compose releases emit either a JSON array or one JSON object per line.
    return json.loads(raw) if raw.startswith('[') else [json.loads(line) for line in raw.splitlines()]
