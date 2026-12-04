#!/usr/bin/env bash
# Isolated native integration services for Linux x86_64; no sudo or Docker.
set -euo pipefail
umask 077
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$PROJECT_ROOT/data/runtime"
PYTHON="$PROJECT_ROOT/.venv/bin/python"
PG="$RUNTIME_DIR/postgres/bin"
SOLR="$RUNTIME_DIR/solr-9.11.0-slim/bin/solr"
ENV_FILE="$PROJECT_ROOT/.env.integration"
export PROJECT_ROOT RUNTIME_DIR ENV_FILE

download() {
  local url="$1" target="$2" checksum="$3" algorithm="$4"
  if [[ ! -f "$target" ]]; then
    curl -fsSL --retry 2 --connect-timeout 15 --max-time 240 "$url" -o "$target.partial"
    mv "$target.partial" "$target"
  fi
  "$PYTHON" - "$target" "$checksum" "$algorithm" <<'PY'
import hashlib, pathlib, sys
path, expected, algorithm = sys.argv[1:]
actual = hashlib.new(algorithm, pathlib.Path(path).read_bytes()).hexdigest()
if actual != expected:
    raise SystemExit(f"Checksum mismatch: {path}")
PY
}

setup() {
  [[ -x "$PYTHON" ]] || { echo "Install project dependencies into .venv first." >&2; exit 1; }
  [[ "$(uname -sm)" == "Linux x86_64" ]] || { echo "This helper requires Linux x86_64." >&2; exit 1; }
  mkdir -p "$RUNTIME_DIR/downloads" "$RUNTIME_DIR/bin" "$RUNTIME_DIR/logs" "$RUNTIME_DIR/pgsocket" "$RUNTIME_DIR/seaweed"
  download https://downloads.apache.org/solr/solr/9.11.0/solr-9.11.0-slim.tgz \
    "$RUNTIME_DIR/downloads/solr-9.11.0-slim.tgz" \
    a8b51207c898a2c59fbcde70ad5ba5cf48582d4c7bf44a0e3dbfc4cbfe70483a29b9246b1842ad0253484f663e27eef11757abd6f8fd264517bd7cbed70b3621 sha512
  download https://repo.maven.apache.org/maven2/io/zonky/test/postgres/embedded-postgres-binaries-linux-amd64/16.16.0/embedded-postgres-binaries-linux-amd64-16.16.0.jar \
    "$RUNTIME_DIR/downloads/postgres-16.16.jar" \
    585c1697098e5fbc8716b26901cdb3a829e6f3be5b5efa13dfe87b7e5cc55f5b sha256
  download https://github.com/seaweedfs/seaweedfs/releases/download/4.56/linux_amd64.tar.gz \
    "$RUNTIME_DIR/downloads/seaweedfs-4.56.tar.gz" \
    a8e88eddf8d3d11bcc1ed9da13f005a62f30d2c960d0f33e1ad1c34642223a77 sha256
  "$PYTHON" <<'PY'
import io, json, os, pathlib, secrets, tarfile, zipfile
root = pathlib.Path(os.environ['PROJECT_ROOT'])
base = pathlib.Path(os.environ['RUNTIME_DIR'])
for filename, target, executable in [
    ('solr-9.11.0-slim.tgz', base, base/'solr-9.11.0-slim/bin/solr'),
    ('seaweedfs-4.56.tar.gz', base/'bin', base/'bin/weed'),
]:
    if not executable.exists():
        with tarfile.open(base/'downloads'/filename) as archive:
            archive.extractall(target, filter='data')
if not (base/'postgres/bin/postgres').exists():
    with zipfile.ZipFile(base/'downloads/postgres-16.16.jar') as jar:
        with tarfile.open(fileobj=io.BytesIO(jar.read('postgres-linux-x86_64.txz'))) as archive:
            archive.extractall(base/'postgres', filter='data')
env = pathlib.Path(os.environ['ENV_FILE'])
if not env.exists():
    pg_password = secrets.token_hex(24)
    values = {
        'DATABASE_URL': f'postgresql://timemachine:{pg_password}@127.0.0.1:15432/timemachine',
        'SOLR_URL': 'http://127.0.0.1:18983/solr/timemachine',
        'S3_ENDPOINT_URL': 'http://127.0.0.1:18333',
        'S3_BUCKET': 'open-timemachine',
        'S3_REGION': 'us-east-1',
        'S3_ACCESS_KEY': secrets.token_hex(16),
        'S3_SECRET_KEY': secrets.token_hex(32),
        'API_KEY': secrets.token_hex(32),
        'ADMIN_API_KEY': secrets.token_hex(32),
        'WORKER_POLL_SECONDS': '0.25',
    }
    env.write_text(''.join(f'{key}={value}\n' for key, value in values.items()))
env.chmod(0o600)
values = dict(line.split('=',1) for line in env.read_text().splitlines() if line and not line.startswith('#'))
from urllib.parse import urlsplit
(base/'pg-password').write_text(urlsplit(values['DATABASE_URL']).password+'\n')
(base/'pg-password').chmod(0o600)
config = {'identities': [{'name':'integration', 'credentials': [{
    'accessKey':values['S3_ACCESS_KEY'], 'secretKey':values['S3_SECRET_KEY']}],
    'actions':['Admin','Read','Write','List','Tagging']}]}
(base/'seaweed/s3.json').write_text(json.dumps(config))
(base/'seaweed/s3.json').chmod(0o600)
exclude=root/'.git/info/exclude'
if exclude.parent.is_dir() and '.env.integration' not in exclude.read_text():
    with exclude.open('a') as out:out.write('\n.env.integration\n')
PY
  if [[ ! -f "$RUNTIME_DIR/pgdata/PG_VERSION" ]]; then
    "$PG/initdb" -D "$RUNTIME_DIR/pgdata" --username=timemachine --pwfile="$RUNTIME_DIR/pg-password" \
      --auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C > "$RUNTIME_DIR/logs/initdb.log"
  fi
  echo "Integration binaries and private configuration ready under data/runtime."
}

load_env() {
  [[ -f "$ENV_FILE" ]] || { echo "Run $0 setup first." >&2; exit 1; }
  set -a
  # Generated locally by setup, never downloaded.
  source "$ENV_FILE"
  set +a
}

start() {
  setup
  load_env
  if ! "$PG/pg_ctl" -D "$RUNTIME_DIR/pgdata" status > /dev/null 2>&1; then
    "$PG/pg_ctl" -D "$RUNTIME_DIR/pgdata" -l "$RUNTIME_DIR/logs/postgres.log" \
      -o "-h 127.0.0.1 -p 15432 -k $RUNTIME_DIR/pgsocket" -w start
  fi
  "$PYTHON" <<'PY'
import os, psycopg
url = os.environ['DATABASE_URL'].rsplit('/',1)[0]+'/postgres'
with psycopg.connect(url, autocommit=True) as conn:
    if not conn.execute("SELECT 1 FROM pg_database WHERE datname='timemachine'").fetchone():
        conn.execute('CREATE DATABASE timemachine')
PY
  if ! curl -fsS --max-time 2 http://127.0.0.1:18983/solr/admin/info/system > /dev/null; then
    "$PYTHON" <<'PY'
import os,pathlib,subprocess,time,urllib.request
base=pathlib.Path(os.environ['RUNTIME_DIR'])
env={**os.environ,'SOLR_JETTY_HOST':'127.0.0.1','SOLR_ULIMIT_CHECKS':'false'}
with (base/'logs/solr-start.log').open('a') as log:
    child=subprocess.Popen([str(base/'solr-9.11.0-slim/bin/solr'),'start','-f','-p','18983',
                            '-m','512m','--host','127.0.0.1'],env=env,stdout=log,stderr=log,
                           stdin=subprocess.DEVNULL,start_new_session=True)
(base/'solr-launch.pid').write_text(str(child.pid)+'\n')
for attempt in range(60):
    try:
        urllib.request.urlopen('http://127.0.0.1:18983/solr/admin/info/system',timeout=2).close()
        break
    except Exception:
        if child.poll() is not None or attempt==59:raise
        time.sleep(1)
(base/'solr-9.11.0-slim/bin/solr-18983.pid').write_text(str(child.pid)+'\n')
PY
  fi
  "$PYTHON" <<'PY'
import urllib.request,json
base='http://127.0.0.1:18983/solr/admin/cores'
data=json.load(urllib.request.urlopen(base+'?action=STATUS&core=timemachine&wt=json'))
if not data['status'].get('timemachine'):
    json.load(urllib.request.urlopen(base+'?action=CREATE&name=timemachine&configSet=_default&wt=json'))
PY
  if [[ ! -f "$RUNTIME_DIR/seaweed.pid" ]] || ! kill -0 "$(cat "$RUNTIME_DIR/seaweed.pid")" 2>/dev/null; then
    "$PYTHON" <<'PY'
import os,pathlib,subprocess
base=pathlib.Path(os.environ['RUNTIME_DIR'])
args=[str(base/'bin/weed'),'server','-ip=127.0.0.1','-ip.bind=127.0.0.1',
      f'-dir={base}/seaweed','-master.port=19333','-master.volumeSizeLimitMB=1024',
      '-volume.port=18080','-volume.max=16','-filer','-filer.port=18888',
      '-s3','-s3.port=18333','-s3.ip.bind=127.0.0.1',f'-s3.config={base}/seaweed/s3.json']
with (base/'logs/seaweed.log').open('a') as log:
    child=subprocess.Popen(args,cwd=base/'seaweed',stdout=log,stderr=log,
                           stdin=subprocess.DEVNULL,start_new_session=True)
(base/'seaweed.pid').write_text(str(child.pid)+'\n')
PY
  fi
  "$PYTHON" <<'PY'
import os,time,boto3
from botocore.config import Config
s3=boto3.client('s3',endpoint_url=os.environ['S3_ENDPOINT_URL'],
    aws_access_key_id=os.environ['S3_ACCESS_KEY'],aws_secret_access_key=os.environ['S3_SECRET_KEY'],
    region_name='us-east-1',config=Config(connect_timeout=2,read_timeout=10,retries={'max_attempts':0}))
for attempt in range(30):
    try:
        names=[b['Name'] for b in s3.list_buckets()['Buckets']]
        if os.environ['S3_BUCKET'] not in names:s3.create_bucket(Bucket=os.environ['S3_BUCKET'])
        s3.put_object(Bucket=os.environ['S3_BUCKET'],Key='_integration/ready',Body=b'ready')
        assert s3.get_object(Bucket=os.environ['S3_BUCKET'],Key='_integration/ready')['Body'].read()==b'ready'
        s3.delete_object(Bucket=os.environ['S3_BUCKET'],Key='_integration/ready')
        break
    except Exception:
        if attempt==29:raise
        time.sleep(1)
PY
  status
}

status() {
  load_env
  "$PYTHON" <<'PY'
import os,json,urllib.request,psycopg,boto3
from botocore.config import Config
with psycopg.connect(os.environ['DATABASE_URL']) as conn:
    version=conn.execute('SELECT version()').fetchone()[0].split(' on ')[0]
print('Postgres:',version,'at 127.0.0.1:15432')
data=json.load(urllib.request.urlopen('http://127.0.0.1:18983/solr/admin/info/system',timeout=5))
print('Solr:',data['lucene']['solr-spec-version'],'at',os.environ['SOLR_URL'])
s3=boto3.client('s3',endpoint_url=os.environ['S3_ENDPOINT_URL'],
    aws_access_key_id=os.environ['S3_ACCESS_KEY'],aws_secret_access_key=os.environ['S3_SECRET_KEY'],
    region_name='us-east-1',config=Config(connect_timeout=3,read_timeout=15,retries={'max_attempts':0}))
s3.head_bucket(Bucket=os.environ['S3_BUCKET'])
key='_integration/healthcheck';payload=b'open-timemachine integration storage check\n'
s3.put_object(Bucket=os.environ['S3_BUCKET'],Key=key,Body=payload)
assert s3.get_object(Bucket=os.environ['S3_BUCKET'],Key=key)['Body'].read()==payload
s3.delete_object(Bucket=os.environ['S3_BUCKET'],Key=key)
print('S3: authenticated PUT/GET/DELETE passed at',os.environ['S3_ENDPOINT_URL'])
print('Credentials: .env.integration (mode 0600; values not printed)')
PY
}

fixture() {
  mkdir -p "$PROJECT_ROOT/data/fixtures"
  download https://raw.githubusercontent.com/webrecorder/warcio/b9036802318d20a2dec8d58e56a8dacb543fa3ef/test/data/example.warc.gz \
    "$PROJECT_ROOT/data/fixtures/warcio-example.warc.gz" \
    5144459799b3bcb894d5143e0d8171c20c591a41733608e8392346e95e0bcf6b sha256
  "$PYTHON" <<'PY'
import json,os,pathlib
base=pathlib.Path(os.environ['PROJECT_ROOT'])/'data/fixtures'
metadata={
    'url':'https://raw.githubusercontent.com/webrecorder/warcio/b9036802318d20a2dec8d58e56a8dacb543fa3ef/test/data/example.warc.gz',
    'revision':'b9036802318d20a2dec8d58e56a8dacb543fa3ef',
    'sha256':'5144459799b3bcb894d5143e0d8171c20c591a41733608e8392346e95e0bcf6b',
    'bytes':3816,'purpose':'Public upstream test fixture, not web archive coverage',
}
(base/'warcio-example.warc.source.json').write_text(json.dumps(metadata,indent=2)+'\n')
print('Verified upstream fixture: data/fixtures/warcio-example.warc.gz (3816 bytes)')
PY
}

stop() {
  if [[ -f "$RUNTIME_DIR/seaweed.pid" ]]; then
    pid="$(cat "$RUNTIME_DIR/seaweed.pid")"
    if [[ -r "/proc/$pid/cmdline" ]] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -Fq "$RUNTIME_DIR/bin/weed"; then
      kill "$pid"
    fi
    rm "$RUNTIME_DIR/seaweed.pid"
  fi
  [[ ! -x "$SOLR" ]] || "$SOLR" stop -p 18983
  if [[ -x "$PG/pg_ctl" ]] && "$PG/pg_ctl" -D "$RUNTIME_DIR/pgdata" status > /dev/null 2>&1; then
    "$PG/pg_ctl" -D "$RUNTIME_DIR/pgdata" -m fast -w stop
  fi
}

case "${1:-status}" in
  setup) setup ;;
  start) start ;;
  stop) stop ;;
  status) status ;;
  fixture) fixture ;;
  *) echo "Usage: $0 {setup|start|status|stop|fixture}" >&2; exit 2 ;;
esac
