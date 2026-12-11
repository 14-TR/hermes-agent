"""A LOCAL session's ``/<bundle>`` runs through the canonical ``slash.exec`` (``execute_command``).

The desktop sends every slash command there; it had no bundle step, so ``/<bundle>`` answered
``unsupported_command`` while the CLI, the TUI and the messaging gateway loaded the bundle.
"""
import asyncio
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import signal
import threading

from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket


def _skill(root, name):
    d = root / name
    d.mkdir(parents=True)
    (d / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: {name} skill.\n---\n\n# {name}\n\nBODY_{name.upper()}\n')


def test_local_session_bundle_loads_every_member_skill(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user, work = tmp_path / 'state', tmp_path / 'user', tmp_path / 'work'
    home.mkdir(mode=0o700)
    user.mkdir()
    work.mkdir()
    _skill(home / 'skills', 'one')
    _skill(home / 'skills', 'two')
    (home / 'skill-bundles').mkdir()
    (home / 'skill-bundles' / 'pack.yaml').write_text('name: pack\nskills: [one, two]\n')
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.requests = []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False},
        'model': {'provider': 'custom', 'default': 'bundle-model', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}}}))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1')
    out = {}

    async def probe(desc):
        async with websocket(home, desc) as ws:
            created = await rpc(ws, 'session.create', request_id='bundle', source='cli', toolsets=['todo'], cwd=str(work))
            sid = created['result']['session_id']
            for command in ('pack do the thing', 'one do the thing', 'no-such-bundle go'):
                out[command] = await rpc(ws, 'slash.exec', session_id=sid, command=command)
            out['dispatch pack'] = await rpc(ws, 'command.dispatch', session_id=sid, name='pack', arg='via dispatch')
    try:
        with daemon(root, home, env, barrier=False) as (proc, desc):
            asyncio.run(probe(desc))
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=20)
    finally:
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=5)

    bundle = out['pack do the thing'].get('result')
    assert bundle, out['pack do the thing']
    assert bundle['type'] == 'skill' and bundle['name'] == 'pack', bundle
    # Every member skill's body, then the user's instruction; the bubble shows the invocation only.
    assert 'BODY_ONE' in bundle['message'] and 'BODY_TWO' in bundle['message'], bundle['message']
    assert 'do the thing' in bundle['message'], bundle['message']
    assert 'BODY_ONE' not in (bundle.get('display') or ''), bundle.get('display')
    dispatched = out['dispatch pack'].get('result')
    assert dispatched and dispatched['type'] == 'skill' and 'via dispatch' in dispatched['message'], out['dispatch pack']
    # A single skill still runs, and an unknown name is still refused.
    single = out['one do the thing'].get('result')
    assert single and single['type'] == 'skill' and 'BODY_TWO' not in single['message'], out['one do the thing']
    assert 'unsupported_command' in json.dumps(out['no-such-bundle go'].get('error')), out['no-such-bundle go']
