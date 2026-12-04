#!/usr/bin/env bash
# Reuse pinned upstream Firecrawl. Source and build products stay under data/.
set -euo pipefail
umask 077
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$PROJECT_ROOT/.venv/bin/python"
RUNTIME_DIR="$PROJECT_ROOT/data/runtime"
SOURCE_DIR="$PROJECT_ROOT/data/vendor/firecrawl"
LOCAL_SOURCE="$PROJECT_ROOT/data/vendor/firecrawl-local/firecrawl-local-0.1.1"
LOCAL_BIN="$RUNTIME_DIR/firecrawl-local/bin/firecrawl-local"
CHROME_BIN="$RUNTIME_DIR/chrome-158.0.8127.107/chrome-linux64/chrome"
SERVER_COMMIT=7666c1f9ae8720a6bba271e0f60b6a217f8a5210
export PROJECT_ROOT RUNTIME_DIR SOURCE_DIR LOCAL_SOURCE LOCAL_BIN CHROME_BIN SERVER_COMMIT

server_source() {
  mkdir -p "$PROJECT_ROOT/data/vendor"
  if [[ ! -d "$SOURCE_DIR/.git" ]]; then
    git clone --depth 1 --branch v2.11.162 \
      https://github.com/firecrawl/firecrawl.git "$SOURCE_DIR"
  fi
  [[ "$(git -C "$SOURCE_DIR" rev-parse HEAD)" == "$SERVER_COMMIT" ]] || {
    echo "Existing checkout differs from pinned release; refusing to overwrite it." >&2; exit 1;
  }
  "$PYTHON" <<'PY'
import os,pathlib,secrets
target=pathlib.Path(os.environ['SOURCE_DIR'])/'.env'
if not target.exists():
    target.write_text('USE_DB_AUTHENTICATION=false\nPOSTGRES_USER=postgres\n'
                      'POSTGRES_DB=postgres\nPORT=127.0.0.1:3002\n'
                      f'POSTGRES_PASSWORD={secrets.token_hex(32)}\n')
target.chmod(0o600)
PY
  echo "Pinned upstream server checkout ready: data/vendor/firecrawl (v2.11.162)."
  echo "On a Docker host: cd data/vendor/firecrawl && docker compose up --build -d"
}

local_build() {
  mkdir -p "$RUNTIME_DIR/downloads" "$PROJECT_ROOT/data/vendor/firecrawl-local"
  if [[ ! -f "$RUNTIME_DIR/downloads/firecrawl-local-0.1.1.crate" ]]; then
    curl -fsSL --retry 2 --max-time 120 \
      https://static.crates.io/crates/firecrawl-local/firecrawl-local-0.1.1.crate \
      -o "$RUNTIME_DIR/downloads/firecrawl-local-0.1.1.crate"
  fi
  "$PYTHON" <<'PY'
import hashlib,os,pathlib,tarfile
root=pathlib.Path(os.environ['PROJECT_ROOT']);base=pathlib.Path(os.environ['RUNTIME_DIR'])
path=base/'downloads/firecrawl-local-0.1.1.crate'
assert hashlib.sha256(path.read_bytes()).hexdigest()=='5a0f837d8b3687aab45c6d4ad5c2dddf21849c883501e24145df4c32787be964'
if not pathlib.Path(os.environ['LOCAL_SOURCE']).exists():
    with tarfile.open(path) as archive:archive.extractall(root/'data/vendor/firecrawl-local',filter='data')
PY
  cargo install --path "$LOCAL_SOURCE" --locked --root "$RUNTIME_DIR/firecrawl-local" \
    --target-dir "$RUNTIME_DIR/firecrawl-build" --debug
  "$LOCAL_BIN" --version
}

start_local() {
  [[ -x "$LOCAL_BIN" ]] || { echo "Run $0 local first." >&2; exit 1; }
  export FIRECRAWL_TEST_MODE="${1:-static}"
  if [[ "$FIRECRAWL_TEST_MODE" == js && ! -x "$CHROME_BIN" ]]; then
    echo "Run $0 browser first." >&2; exit 1
  fi
  "$PYTHON" <<'PY'
import os,pathlib,subprocess,time,urllib.request
base=pathlib.Path(os.environ['RUNTIME_DIR']);base.mkdir(parents=True,exist_ok=True)
js=os.environ['FIRECRAWL_TEST_MODE']=='js';port=3003 if js else 3002
suffix='-js' if js else ''
pidfile=base/f'firecrawl-local{suffix}.pid'
if pidfile.exists():
    pid=int(pidfile.read_text());cmdline=pathlib.Path(f'/proc/{pid}/cmdline')
    if cmdline.exists() and os.environ['LOCAL_BIN'].encode() in cmdline.read_bytes():
        print(f'Firecrawl Local already running on 127.0.0.1:{port}');raise SystemExit(0)
(base/f'firecrawl-home{suffix}').mkdir(exist_ok=True)
env={**os.environ,'FIRECRAWL_CLOUD':'off','FIRECRAWL_LOCAL_BROWSER':'always' if js else 'never',
     'FIRECRAWL_LOCAL_HOME':str(base/f'firecrawl-home{suffix}')}
if js:env['FIRECRAWL_CHROME_PATH']=os.environ['CHROME_BIN']
with (base/f'firecrawl-local{suffix}.log').open('a') as log:
    child=subprocess.Popen([os.environ['LOCAL_BIN'],'serve','--host','127.0.0.1','--port',str(port)],
                           env=env,stdout=log,stderr=log,stdin=subprocess.DEVNULL,start_new_session=True)
pidfile.write_text(str(child.pid)+'\n')
for attempt in range(30):
    try:
        urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=2).close()
        print(f'Firecrawl Local serving on 127.0.0.1:{port}; FIRECRAWL_CLOUD=off')
        break
    except Exception:
        if child.poll() is not None or attempt==29:raise
        time.sleep(1)
PY
}

smoke_local() {
  "$PYTHON" <<'PY'
import json,os,pathlib,urllib.request
url='http://127.0.0.1:3002/v2/scrape'
request=urllib.request.Request(url,data=json.dumps({'url':'https://example.com',
    'formats':['markdown','rawHtml'],'timeout':60000}).encode(),headers={'Content-Type':'application/json'})
with urllib.request.urlopen(request,timeout=75) as response:result=json.load(response)
assert result.get('success') and result.get('data',{}).get('markdown'),result
assert result['data'].get('metadata',{}).get('statusCode')==200,result
assert result['data'].get('source')=='local',result
path=pathlib.Path(os.environ['RUNTIME_DIR'])/'firecrawl-smoke.json'
path.write_text(json.dumps(result,indent=2)+'\n')
print('Official Firecrawl Local: real example.com scrape passed; response saved under data/runtime.')
PY
}

browser() {
  mkdir -p "$RUNTIME_DIR/downloads"
  if [[ ! -f "$RUNTIME_DIR/downloads/chrome-158.0.8127.107-linux64.zip" ]]; then
    curl -fsSL --retry 1 --max-time 180 --max-filesize 524288000 \
      https://storage.googleapis.com/chrome-for-testing-public/158.0.8127.107/linux64/chrome-linux64.zip \
      -o "$RUNTIME_DIR/downloads/chrome-158.0.8127.107-linux64.zip"
  fi
  "$PYTHON" <<'PY'
import hashlib,os,pathlib,zipfile
base=pathlib.Path(os.environ['RUNTIME_DIR']);path=base/'downloads/chrome-158.0.8127.107-linux64.zip'
assert hashlib.sha256(path.read_bytes()).hexdigest()=='6cd5523dce2a8fe69e1578f36602afcee2ddda3d89ca8030abe25d60929353f7'
if not pathlib.Path(os.environ['CHROME_BIN']).exists():
    with zipfile.ZipFile(path) as archive:archive.extractall(base/'chrome-158.0.8127.107')
for name in ['chrome','chrome_crashpad_handler','chrome_sandbox']:
    path=base/'chrome-158.0.8127.107/chrome-linux64'/name
    if path.exists():path.chmod(0o755)
PY
  "$CHROME_BIN" --version
}

smoke_js() {
  "$PYTHON" <<'PY'
import hashlib,json,os,pathlib,re,urllib.request
results=[]
for port in [3002,3003]:
    request=urllib.request.Request(f'http://127.0.0.1:{port}/v2/scrape',
        data=json.dumps({'url':'https://example.com','formats':['markdown','rawHtml'],'timeout':90000}).encode(),
        headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(request,timeout=100) as response:result=json.load(response)
    assert result.get('success') and result['data'].get('source')=='local'
    results.append(result)
static,rendered=[result['data'] for result in results]
assert rendered['metadata']['engine']=='local-browser'
count=lambda value:len(re.findall(r'<p(?:\s|>)',value.get('rawHtml',''),re.I))
assert count(rendered)>count(static),'Rendered DOM did not add expected JavaScript-generated paragraphs'
assert '<script src=/s.js>' in static['rawHtml'],'Expected external script not present in initial HTML'
with urllib.request.urlopen('https://example.com/s.js',timeout=20) as response:script=response.read()
assert b'insertAdjacentHTML' in script
for language in ['ar','zh','fr','ru','es']:
    assert f'<p lang={language}'.encode() in script
    pattern=rf'<p\b[^>]*\blang=[\"\x27]?{language}\b'
    assert re.search(pattern,rendered['rawHtml']),f'Missing script-generated {language} paragraph'
    assert not re.search(pattern,static['rawHtml']),f'{language} paragraph was already in initial HTML'
evidence={'static_engine':static['metadata']['engine'],'browser_engine':rendered['metadata']['engine'],
          'static_paragraphs':count(static),'rendered_paragraphs':count(rendered),
          'static_markdown_chars':len(static['markdown']),'rendered_markdown_chars':len(rendered['markdown']),
          'static_html_sha256':hashlib.sha256(static['rawHtml'].encode()).hexdigest(),
          'rendered_dom_sha256':hashlib.sha256(rendered['rawHtml'].encode()).hexdigest(),
          'page_script_sha256':hashlib.sha256(script).hexdigest(),
          'verified_script_mechanism':'insertAdjacentHTML adds five translated paragraphs absent from static HTML',
          'limitation':'Static HTML and rendered DOM are separate requests; browser wire response was not intercepted',
          'cloud':'off','chrome_version':'158.0.8127.107','url':'https://example.com'}
base=pathlib.Path(os.environ['RUNTIME_DIR'])
(base/'firecrawl-js-evidence.json').write_text(json.dumps(evidence,indent=2)+'\n')
(base/'example-com-script.js').write_bytes(script)
(base/'firecrawl-js-smoke.json').write_text(json.dumps(results[1],indent=2)+'\n')
print(json.dumps(evidence))
PY
}

stop_local() {
  export FIRECRAWL_TEST_MODE="${1:-static}"
  "$PYTHON" <<'PY'
import os,pathlib,signal
suffix='-js' if os.environ['FIRECRAWL_TEST_MODE']=='js' else ''
path=pathlib.Path(os.environ['RUNTIME_DIR'])/f'firecrawl-local{suffix}.pid'
if path.exists():
    pid=int(path.read_text());cmd=pathlib.Path(f'/proc/{pid}/cmdline')
    if cmd.exists() and os.environ['LOCAL_BIN'].encode() in cmd.read_bytes():
        # start-local/start-js create their own session; include browser children.
        if os.getpgid(pid)==pid:os.killpg(pid,signal.SIGTERM)
        else:os.kill(pid,signal.SIGTERM)
    path.unlink()
PY
}

case "${1:-source}" in
  source) server_source ;;
  local) local_build ;;
  browser) browser ;;
  start-local) start_local ;;
  start-js) start_local js ;;
  smoke-local) smoke_local ;;
  smoke-js) smoke_js ;;
  stop-local) stop_local ;;
  stop-js) stop_local js ;;
  *) echo "Usage: $0 {source|local|browser|start-local|start-js|smoke-local|smoke-js|stop-local|stop-js}" >&2; exit 2 ;;
esac
