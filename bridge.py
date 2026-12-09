#!/usr/bin/env python3
"""Mattermost <-> ACP agent bridge (agent-agnostic: Devin, Claude Code, Codex, Antigravity, ...).

- Listens on the Mattermost WebSocket as the bot (BOT_NAME, default `agent`).
- On a post that @mentions the bot (or a DM, or a follow-up in a thread where a session exists), runs the prompt in an
  ACP agent session (one ACP session per thread) and posts the final answer in the same thread.
- The ACP agent is any stdio ACP server, selected by AGENT_PRESET (presets/<name>.json), AGENT_CONFIG (a JSON file) or
  AGENT_CMD (a command line).
- Shows the typing indicator while working.
- ACP session/request_permission is NEVER auto-approved: it is rendered as an interactive message (buttons) tagged to the
  requesting user. Buttons POST to http://127.0.0.1:8066/action (Mattermost integration). Only the requester, with the
  per-request secret, can resolve it. Timeout -> reject.
- ACP elicitation/create (ask_user_question) is rendered as buttons (choices) or a thread reply (free text).
"""
import sys, uuid, asyncio, json, os, re, secrets, time, hmac, logging, html, shlex
import aiohttp
from aiohttp import web

R = os.path.dirname(os.path.abspath(__file__))
MM = os.environ.get('MM_URL', 'http://127.0.0.1:8065')
SITE = os.environ.get('MM_SITEURL', MM)   # public URL of Mattermost (WebSocket Origin header)
BOT_NAME = os.environ.get('BOT_NAME', 'agent')
TOKEN = os.environ.get('MM_BOT_TOKEN') or open(os.environ.get('MM_BOT_TOKEN_FILE', f'{R}/secrets/bot.token')).read().strip()
ACTION_PORT = int(os.environ.get('ACTION_PORT', '8066'))
ACTION_URL = f'http://127.0.0.1:{ACTION_PORT}/action'
WORKDIR = os.environ.get('AGENT_WORKDIR', f'{R}/agent-workdir')

def load_agent_config():
    """Agent launch config: AGENT_CONFIG=<json file> > AGENT_PRESET=<presets/<name>.json> > presets/devin.json.
    AGENT_CMD (shell-style command line) overrides the command of the chosen config. `{root}` in args = this directory."""
    path = os.environ.get('AGENT_CONFIG')
    preset = os.environ.get('AGENT_PRESET')
    if not path and preset:
        path = preset if (os.sep in preset or preset.endswith('.json')) else os.path.join(R, 'presets', f'{preset}.json')
    if not path:
        path = os.path.join(R, 'presets', 'devin.json')
    with open(path) as f:
        cfg = json.load(f)
    cmd = cfg.get('command') or []
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    if os.environ.get('AGENT_CMD'):
        cmd = shlex.split(os.environ['AGENT_CMD'])
    cmd = [os.path.expanduser(a.replace('{root}', R)) if i == 0 else a.replace('{root}', R) for i, a in enumerate(cmd)]
    if not cmd:
        raise SystemExit(f'agent config {path} has no "command"')
    return {'path': path, 'name': cfg.get('name') or os.path.basename(cmd[0]), 'command': cmd,
            'env': {str(k): str(v) for k, v in (cfg.get('env') or {}).items()},
            'summary_mode': cfg.get('summary_mode') or ''}

AGENT = load_agent_config()
AGENT_NAME = os.environ.get('AGENT_NAME', AGENT['name'])
AGENT_LOG = os.environ.get('AGENT_LOG', f'{R}/logs/agent-acp.log')
PERM_TIMEOUT = int(os.environ.get('PERM_TIMEOUT', '600'))
PROMPT_TIMEOUT = int(os.environ.get('PROMPT_TIMEOUT', '1800'))
CONTINUE_THREAD = os.environ.get('CONTINUE_THREAD', '1') == '1'
IDLE_RECYCLE = int(os.environ.get('IDLE_RECYCLE', '1800'))
SLEEP_JUMP = int(os.environ.get('SLEEP_JUMP', '60'))
WATCHDOG_INTERVAL = int(os.environ.get('WATCHDOG_INTERVAL', '20'))
SESSION_MAP = os.environ.get('SESSION_MAP', f'{R}/data/sessions.json')   # legacy thread->sid map (migrated into SESSION_STATE)
SESSION_STATE = os.environ.get('SESSION_STATE', f'{R}/data/session-state.json')
CONTEXT_MESSAGE_LIMIT = int(os.environ.get('CONTEXT_MESSAGE_LIMIT', '40'))
SESSION_POLICY = os.environ.get('SESSION_POLICY', 'thread').strip().lower()   # thread | channel (DMs always one session)
MAX_TURNS_PER_SESSION = int(os.environ.get('MAX_TURNS_PER_SESSION', '30'))    # 0 = unlimited
SESSION_MAX_CHARS = int(os.environ.get('SESSION_MAX_CHARS', '200000'))        # cumulative prompt+reply chars per session before rollover, 0 = off
SUMMARY_ENABLED = os.environ.get('SUMMARY_ENABLED', '1') == '1'
SUMMARY_MIN_POSTS = int(os.environ.get('SUMMARY_MIN_POSTS', '10'))            # aged-out posts needed before the summary is updated
SUMMARY_MAX_CHARS = int(os.environ.get('SUMMARY_MAX_CHARS', '3000'))          # target/cap of the summary text
SUMMARY_INPUT_MAX_CHARS = int(os.environ.get('SUMMARY_INPUT_MAX_CHARS', '40000'))  # per summarizer call (older input is chunked)
SUMMARY_TIMEOUT = int(os.environ.get('SUMMARY_TIMEOUT', '120'))
SUMMARY_DIR = f'{R}/data/summaries'
SUMMARY_WORKDIR = f'{R}/data/summarizer-workdir'
PROMPT_DEBUG = os.environ.get('PROMPT_DEBUG', '1') == '1'
REACTION_TRIGGER = os.environ.get('REACTION_TRIGGER', '1') == '1'
REACTION_DEBOUNCE = float(os.environ.get('REACTION_DEBOUNCE', '5'))
TURN_STATES = f'{R}/data/turn-states'
CONTEXT_MODE = os.environ.get('CONTEXT_MODE', 'auto')          # auto = session/load if supported, else transcript | load | transcript | off
CONTEXT_MAX_CHARS = int(os.environ.get('CONTEXT_MAX_CHARS', '20000'))   # raw window char budget (newest-first fill)
CONTEXT_MAX_POSTS = int(os.environ.get('CONTEXT_MAX_POSTS', '60'))
TURN_STATE = f'{R}/data/turn-state.json'
REACTIONS = os.environ.get('REACTIONS', '1') == '1'
def mcp_servers(mcp_id):
    return [{'name': 'mattermost', 'command': sys.executable, 'args': [f'{R}/mcp_mattermost.py'], 'env': [{'name': 'MCP_ID', 'value': mcp_id}]}] if REACTIONS else []
REACTION_HINT = (f'\n\n[システム注記: あなたはMattermost上のbot「{BOT_NAME}」です。MCPツール mattermost の add_reaction / remove_reaction で、'
                 'メッセージに絵文字リアクション（スタンプ）を付けられます。post="current" は今回の依頼のメッセージです。'
                 '👀（受付）と ✅（完了）はブリッジが自動で付けるので、あなたは付けないでください。それ以外のリアクションは任意です。]')
SYSTEM_HINT = REACTION_HINT + ('\n[返信ルール: 返信は必要最小限に。依頼がリアクション（スタンプ）だけで完全に満たされる場合や、リアクションで十分に'
    '応答できる場合は、テキストを投稿しないこと。その場合や、返信が不要な場合は、ツールを呼ばずに出力を正確に「NO_REPLY」だけにすること。]')
MAX_POST = 15000
MAX_CONCURRENT = int(os.environ.get('MAX_CONCURRENT', '3'))              # turns running at the same time (others wait, marked with a hourglass reaction)
STEER_INTERRUPT = os.environ.get('STEER_INTERRUPT', '1') == '1'          # mid-turn redirect ("待って…", "stop", "!steer", stop reaction) cancels the running turn
STEER_BATCH = os.environ.get('STEER_BATCH', '1') == '1'                  # other mid-turn messages are queued and delivered together after the turn
STATUS_POST = os.environ.get('STATUS_POST', '1') == '1'                  # progress status post during long tool calls
STATUS_DELAY = float(os.environ.get('STATUS_DELAY', '20'))              # show progress if no ack text and a tool call has been running this long (s)
STATUS_DELAY_ACKED = float(os.environ.get('STATUS_DELAY_ACKED', '60'))  # ... if the agent already posted an ack (s)
STATUS_INTERVAL = float(os.environ.get('STATUS_INTERVAL', '8'))         # min seconds between status edits
ACK_REACTIONS = os.environ.get('ACK_REACTIONS', '1') == '1'              # bridge adds eyes on turn start, then white_check_mark / warning / stop_button
ACK_TEXT_HINT = os.environ.get('ACK_TEXT_HINT', '1') == '1'              # tell the agent to post a one-line ack (post_message) before long work
STOP_EMOJIS = {'octagonal_sign', 'stop_sign', 'no_entry', 'no_entry_sign', 'stop_button'}
INTERRUPT_NOTE = ('[システム注記: 直前のターンはユーザーによって中断されました（previous turn was interrupted by the user）。'
                  '中断時点までの作業を踏まえ、下の変更を反映して続きから進めてください（continue from where you were with this change）。]\n')
if ACK_TEXT_HINT:
    SYSTEM_HINT += ('\n[先行返信ルール: 複数回のツール呼び出しが必要になりそうな依頼や、30秒以上かかりそうな作業では、作業を始める前にまず post_message ツール'
                    '（MCP mattermost）で「最初に何をするか」を1行だけ投稿すること（例: 「まずリポジトリ構成を確認します」）。その後に作業し、最後に通常の返答を書く（先行返信と同じ内容を繰り返さない）。'
                    'すぐ答えられる短い依頼では post_message を使わず、直接答えること。作業中にユーザーから「待って」等の中断が入ることがあり、その場合は新しい指示に従うこと。]')

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('bridge')


def fmt_t(s): return f'{s // 60}分' if s >= 120 else f'{s}秒'

def jdump(o): return json.dumps(o, ensure_ascii=False)


class MMApi:
    def __init__(self):
        self.s = None; self.bot_id = None; self.users = {}
    async def start(self):
        self.s = aiohttp.ClientSession(headers={'Authorization': 'Bearer ' + TOKEN}, timeout=aiohttp.ClientTimeout(total=30))
        me = await self.call('GET', '/users/me')
        self.bot_id = me['id']; log.info('bot user %s (%s)', me['username'], self.bot_id)
    async def call(self, m, p, d=None):
        async with self.s.request(m, MM + '/api/v4' + p, json=d) as r:
            t = await r.text()
            if r.status >= 300: raise RuntimeError(f'MM {m} {p} -> {r.status} {t[:200]}')
            return json.loads(t) if t else {}
    async def user(self, uid):
        if uid not in self.users: self.users[uid] = await self.call('GET', f'/users/{uid}')
        return self.users[uid]
    async def post(self, channel_id, root_id, message, props=None):
        d = {'channel_id': channel_id, 'root_id': root_id or '', 'message': message}
        if props: d['props'] = props
        return await self.call('POST', '/posts', d)
    async def post_long(self, channel_id, root_id, text):
        text = text.strip() or '(空の応答)'
        parts = [text[i:i + MAX_POST] for i in range(0, len(text), MAX_POST)]
        last = None
        for p in parts: last = await self.post(channel_id, root_id, p)
        return last
    async def update(self, post_id, message, props):
        old = await self.call('GET', f'/posts/{post_id}')
        await self.call('PUT', f'/posts/{post_id}/patch', {'message': message, 'props': props})
    async def typing(self, channel_id, root_id):
        try: await self.call('POST', f'/users/{self.bot_id}/typing', {'channel_id': channel_id, 'parent_id': root_id or ''})
        except Exception as e: log.debug('typing failed %s', e)


class Pending:
    def __init__(self, kind, requester_id, loop):
        self.kind = kind; self.requester_id = requester_id
        self.token = secrets.token_urlsafe(24); self.fut = loop.create_future()
        self.post_id = None; self.opts = {}   # opt id -> (value, label)
        self.closed = False


class Session:
    def __init__(self, sid, key):
        self.sid = sid; self.key = key; self.lock = asyncio.Lock(); self.turn = None; self.text_waiter = None
        self.loaded = False      # True = restored via session/load (has its history)
        self.prefix = None       # transcript to prepend to the next prompt (fallback context), None = nothing pending
        self.loading = False     # True while session/load replays history (those chunks are ignored)
        self.fresh = True        # True = brand-new ACP session (no history inside)
        self.mcp_id = ''         # id passed to this session's MCP server (turn-state lookup)
        self.collector = None    # list: collects agent text for tool-less helper sessions (summarizer)
        self.turns = 0


class Cur:
    """The running turn of one session key (what an interrupt acts on)."""
    def __init__(self, requester):
        self.requester = requester; self.interrupted = False; self.stop_only = False; self.cancelled = False; self.sess = None; self.turn = None

class KeyState:
    def __init__(self): self.running = False; self.queue = []; self.cur = None; self.last_cancelled = False

STEER_RE = re.compile(r'^\s*(?:(?P<cmd>!steer|!stop)(?![\w])|(?P<kw>待って|待て|まって|ストップ|やっぱり|やめて|やめろ|中止|キャンセル|stop(?![\w])|cancel(?![\w])|wait(?![\w])|hold on(?![\w])))', re.I)
STOP_WORDS = re.compile(r'^(?:!steer|!stop|待って|待て|まって|ストップ|やめて|やめろ|中止|キャンセル|stop|cancel|wait|hold on)$', re.I)
def classify_steer(text):
    """None | ('stop', '') | ('steer', new_instruction)"""
    m = STEER_RE.match(text or '')
    if not m: return None
    core = re.sub(r'[\s!！?？。.、,~〜…]+', ' ', text).strip()
    if STOP_WORDS.match(core): return ('stop', '')
    if m.group('cmd'):
        body = text[m.end():].lstrip(' :：\n')
        return ('steer', body) if body else ('stop', '')
    return ('steer', text.strip())

class Turn:
    def __init__(self, channel_id, root_id, requester_id, requester_name):
        self.channel_id = channel_id; self.root_id = root_id
        self.requester_id = requester_id; self.requester_name = requester_name; self.post_id = None
        self.mcp_id = ''; self.started = time.time(); self.active_tools = {}; self.acked = False
        self.chunks = []; self.tools = {}; self.pends = []; self.reacted = False; self.is_reaction_trigger = False


class Acp:
    """JSON-RPC over stdio to the ACP agent process (one process, many sessions)."""
    def __init__(self, bridge):
        self.b = bridge; self.p = None; self.next = 1; self.waiters = {}; self.sessions = {}; self.rd = None; self.ready = None
        self.sessions_by_id = {}; self.last_activity = time.monotonic(); self.recycles = 0; self._recyc = None; self.can_load = False
    def alive(self):
        return bool(self.p and self.p.returncode is None and self.ready and self.ready.done() and not self.ready.exception())
    async def ensure(self):
        if self.alive(): return
        if self.p and self.p.returncode is not None: self.p = None; self.ready = None
        if self.ready is None or self.ready.done():
            self.ready = asyncio.get_event_loop().create_future(); asyncio.ensure_future(self._boot())
        await self.ready
    async def recycle(self, reason):
        """Kill the ACP agent process (if any), drop all sessions, close open permission cards, and start fresh."""
        if self._recyc is None: self._recyc = asyncio.Lock()
        async with self._recyc:
            await self._recycle(reason)
    async def _recycle(self, reason):
        self.recycles += 1
        log.warning('recycling ACP agent (#%d): %s', self.recycles, reason)
        p = self.p; self.p = None; self.ready = None
        if p and p.returncode is None:
            try: p.kill()
            except Exception: pass
            try: await asyncio.wait_for(p.wait(), 10)
            except Exception: pass
        for f in self.waiters.values():
            if not f.done(): f.set_exception(RuntimeError('agent acp recycled'))
        self.waiters.clear(); self.sessions.clear(); self.sessions_by_id = {}
        await self.b.close_pending_cards(f'⚠️ {AGENT_NAME}との接続を作り直したため、この確認は無効になりました。もう一度メンションしてください。')
        self.last_activity = time.monotonic()
        await self.ensure()
    async def _boot(self):
        try:
            os.makedirs(WORKDIR, exist_ok=True)
            os.makedirs(os.path.dirname(AGENT_LOG) or '.', exist_ok=True)
            errf = open(AGENT_LOG, 'ab')
            env = dict(os.environ); env.update(AGENT['env'])
            self.p = await asyncio.create_subprocess_exec(
                *AGENT['command'],
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errf, cwd=WORKDIR, limit=1 << 26, env=env)
            log.info('ACP agent started pid=%s cmd=%s (config %s)', self.p.pid, ' '.join(AGENT['command']), AGENT['path'])
            self.sessions_by_id = {}
            self.rd = asyncio.ensure_future(self._read(self.p))
            ir = await self.request('initialize', {'protocolVersion': 1, 'clientCapabilities': {'elicitation': {'form': {}}},
                                              'clientInfo': {'name': 'mattermost-acp-bridge', 'version': '1'}}, boot=True)
            self.can_load = bool(((ir or {}).get('agentCapabilities') or {}).get('loadSession'))
            log.info('agent loadSession=%s', self.can_load)
            self.ready.set_result(True)
        except Exception as e:
            log.error('boot failed: %s', e)
            if self.p and self.p.returncode is None:
                try: self.p.kill()
                except Exception: pass
            if self.ready and not self.ready.done(): self.ready.set_exception(e)
            self.ready = None
    async def _read(self, p):
        try:
            while True:
                line = await p.stdout.readline()
                if not line: break
                try: m = json.loads(line)
                except Exception: continue
                asyncio.ensure_future(self._dispatch(m))
        finally:
            if p is self.p:
                log.warning('ACP agent exited')
                for f in self.waiters.values():
                    if not f.done(): f.set_exception(RuntimeError('agent acp exited'))
                self.waiters.clear(); self.sessions.clear(); self.sessions_by_id = {}; self.ready = None
    def _send(self, o):
        self.p.stdin.write((json.dumps(o) + '\n').encode())
    async def request(self, method, params, boot=False, timeout=None):
        if not boot: await self.ensure()
        i = self.next; self.next += 1
        f = asyncio.get_event_loop().create_future(); self.waiters[i] = f
        try:
            self._send({'jsonrpc': '2.0', 'id': i, 'method': method, 'params': params})
        except (BrokenPipeError, ConnectionResetError) as e:
            raise RuntimeError('agent acp pipe broken: %s' % e)
        try: return await asyncio.wait_for(f, timeout)
        finally: self.waiters.pop(i, None)
    def notify(self, method, params): self._send({'jsonrpc': '2.0', 'method': method, 'params': params})
    async def _dispatch(self, m):
        try:
            if 'method' in m and 'id' in m: await self._on_request(m)
            elif 'method' in m: self._on_notify(m)
            elif 'id' in m:
                f = self.waiters.get(m['id'])
                if f and not f.done():
                    if 'error' in m: f.set_exception(RuntimeError(m['error'].get('message', 'acp error')))
                    else: f.set_result(m.get('result'))
        except Exception as e: log.exception('dispatch error: %s', e)
    def _on_notify(self, m):
        if m['method'] != 'session/update': return
        sid = m['params'].get('sessionId'); u = m['params'].get('update', {})
        s = self.sessions_by_id.get(sid); t = s.turn if s else None
        if s is not None and s.collector is not None and u.get('sessionUpdate') == 'agent_message_chunk':
            c = u.get('content', {})
            if c.get('type') == 'text': s.collector.append(c.get('text', ''))
            return
        if not t or getattr(s, 'loading', False): return
        k = u.get('sessionUpdate')
        if k == 'agent_message_chunk':
            c = u.get('content', {})
            if c.get('type') == 'text': t.chunks.append(c.get('text', ''))
        elif k in ('tool_call', 'tool_call_update'):
            blob = json.dumps(u, ensure_ascii=False)
            if 'add_reaction' in blob: t.reacted = True
            tid = u.get('toolCallId')
            d = t.tools.setdefault(tid, {})
            for kk in ('title', 'kind', 'rawInput'):
                if u.get(kk) is not None: d[kk] = u[kk]
            names = [(d.get('rawInput') or {}).get(x) for x in ('name', 'tool_name', 'toolName')] if isinstance(d.get('rawInput'), dict) else []
            if 'post_message' in str(d.get('title', '')) or any(isinstance(n, str) and n.endswith('post_message') for n in names) or 'mcp_mattermost_post_message' in blob: t.acked = True
            if u.get('status') in ('completed', 'failed'): t.active_tools.pop(tid, None)
            elif k == 'tool_call' or tid in t.active_tools: t.active_tools[tid] = (d.get('kind') or 'other', d.get('title') or '')
    async def _on_request(self, m):
        meth = m['method']; p = m.get('params', {}); rid = m['id']
        try:
            if meth == 'session/request_permission': res = await self.b.on_permission(p)
            elif meth == 'elicitation/create': res = await self.b.on_elicitation(p)
            else:
                self._send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601, 'message': 'method not supported: ' + meth}}); return
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': res})
        except Exception as e:
            log.exception('request %s failed', meth)
            fallback = {'outcome': {'outcome': 'cancelled'}} if meth == 'session/request_permission' else {'action': 'cancel'}
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': fallback})
    # ---- persisted session state: key -> {sid, turns, delivered:{thread_root: [create_at, post_id]}} ----
    def _st_load(self):
        try: return json.load(open(SESSION_STATE))
        except Exception:
            d = {}
            try:   # migrate legacy thread->sid map
                for k, sid in json.load(open(SESSION_MAP)).items(): d[k] = {'sid': sid, 'turns': 0, 'delivered': {}}
            except Exception: pass
            return d
    def _st_save(self, d):
        tmp = SESSION_STATE + '.tmp'
        with open(tmp, 'w') as f: json.dump(d, f)
        os.replace(tmp, SESSION_STATE)
    @staticmethod
    def _k(key): return f'{key[0]}:{key[1]}'
    def map_get(self, key):
        e = self._st_load().get(self._k(key)); return e.get('sid') if e else None
    def st_get(self, key):
        return self._st_load().get(self._k(key)) or {'sid': None, 'turns': 0, 'delivered': {}}
    def st_update(self, key, **kw):
        d = self._st_load(); e = d.setdefault(self._k(key), {'sid': None, 'turns': 0, 'delivered': {}})
        for k, v in kw.items():
            if k == 'delivered': e.setdefault('delivered', {}).update(v)
            else: e[k] = v
        self._st_save(d)
    def map_set(self, key, sid): self.st_update(key, sid=sid)

    async def get_session(self, key):
        """Return the live ACP session for a thread/channel; if none, try session/load of the persisted id, else start a new one."""
        await self.ensure()
        s = self.sessions.get(key)
        ent = self.st_get(key); saved = ent.get('sid')
        def need_rollover():
            if MAX_TURNS_PER_SESSION > 0 and ent.get('turns', 0) >= MAX_TURNS_PER_SESSION:
                return f'MAX_TURNS_PER_SESSION ({ent.get("turns", 0)} turns)'
            if SESSION_MAX_CHARS > 0 and ent.get('chars', 0) >= SESSION_MAX_CHARS:
                return f'SESSION_MAX_CHARS ({ent.get("chars", 0)} chars)'
            return None
        if s:
            why = need_rollover()
            if why:
                log.info('rollover for %s: %s -> fresh session (summary + recent window)', key, why)
                self.sessions.pop(key, None); self.sessions_by_id.pop(s.sid, None)
                saved = None
            else:
                return s
        rollover = need_rollover()
        if rollover and saved:
            log.info('rollover for %s: %s -> fresh session (summary + recent window)', key, rollover)
        if saved and not rollover and self.can_load and CONTEXT_MODE in ('auto', 'load'):
            s = Session(saved, key); s.mcp_id = uuid.uuid4().hex; s.loaded = True; s.loading = True; s.fresh = False; s.turns = ent.get('turns', 0)
            self.sessions_by_id[saved] = s
            try:
                await self.request('session/load', {'sessionId': saved, 'cwd': WORKDIR, 'mcpServers': mcp_servers(s.mcp_id)}, timeout=120)
                await asyncio.sleep(0.5)   # let trailing replay notifications arrive while loading=True
                s.loading = False
                self.sessions[key] = s; self.sessions_by_id[saved] = s
                log.info('loaded ACP session %s for %s (context restored)', saved, key); return s
            except Exception as e:
                self.sessions_by_id.pop(saved, None)
                log.warning('session/load %s failed: %s -> new session + context window', saved, str(e)[:150])
        mid = uuid.uuid4().hex
        r = await self.request('session/new', {'cwd': WORKDIR, 'mcpServers': mcp_servers(mid)})
        s = Session(r['sessionId'], key); s.mcp_id = mid; self.sessions[key] = s; self.sessions_by_id[s.sid] = s
        d = self._st_load(); d[self._k(key)] = {'sid': s.sid, 'turns': 0, 'chars': 0, 'delivered': {}}   # fresh session: nothing delivered yet
        self._st_save(d)
        log.info('new ACP session %s for %s', s.sid, key); return s


class PromptTimeout(RuntimeError): pass

def is_stale_error(e):
    if isinstance(e, PromptTimeout): return False
    m = str(e).lower()
    return any(x in m for x in ('error number 13', 'permission denied', 'permissiondenied', 'broken pipe', 'agent acp exited', 'agent acp recycled', 'connection reset', 'connection closed'))

import unicodedata
def suppress_reason(reply, reacted):
    """Return a reason string if the reply text should not be posted, else None."""
    t = (reply or '').strip()
    if not t: return 'empty'
    if re.fullmatch(r'[\s`*_\"\']*NO_REPLY[\s`*_\"\'。.]*', t, re.I): return 'NO_REPLY'
    if reacted and len(t) <= 40:
        if re.search(r'付けました|つけました|リアクション|スタンプ|added|reacted|reaction', t, re.I): return 'reaction-ack'
        if all(unicodedata.category(c)[0] in 'PSZ' or 0x2190 <= ord(c) <= 0x2BFF or 0x1F000 <= ord(c) <= 0x1FAFF or ord(c) in (0xFE0F, 0x200D, 0x20E3) for c in t): return 'emoji-only'
    return None

class Bridge:
    def session_key(self, ch_id, thread, is_dm):
        if is_dm: return (ch_id, '*dm')
        if SESSION_POLICY == 'channel': return (ch_id, '*channel')
        return (ch_id, thread)

    def __init__(self):
        self.mm = MMApi(); self.acp = Acp(self); self.pending = {}; self.seen = set(); self.active_turns = 0; self.ks = {}; self.sem = asyncio.Semaphore(MAX_CONCURRENT)
        self.loop = None; self.rx_buf = {}; self.sum_locks = {}

    # ---------- interactive messages ----------
    def _attachment(self, title, text, color, actions):
        return {'attachments': [{'color': color, 'title': title, 'text': text, 'actions': actions}]}
    def _actions(self, rid, pend, opts):
        acts = []
        for i, (value, label, style) in enumerate(opts):
            oid = f'o{i}'; pend.opts[oid] = (value, label)
            acts.append({'id': oid, 'name': label, 'type': 'button', 'style': style,
                         'integration': {'url': ACTION_URL, 'context': {'rid': rid, 'tok': pend.token, 'opt': oid}}})
        return acts
    async def ask(self, turn, kind, title, text, opts, color='#FFA500'):
        """Post a button card in the thread, wait for the requester's press. Returns chosen value or None on timeout."""
        rid = secrets.token_urlsafe(9).replace('-', 'a').replace('_', 'b')
        pend = Pending(kind, turn.requester_id, self.loop); self.pending[rid] = pend
        pend.title = title; pend.text = text; turn.pends.append(pend)
        props = self._attachment(title, text, color, self._actions(rid, pend, opts))
        post = await self.mm.post(turn.channel_id, turn.root_id, f'@{turn.requester_name} 確認が必要です。ボタンで選んでください。', props)
        pend.post_id = post['id']
        try:
            return await asyncio.wait_for(pend.fut, PERM_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                await self.mm.call('PUT', f'/posts/{pend.post_id}/patch', {'message': f'@{turn.requester_name} 確認がタイムアウトしました。',
                    'props': {'attachments': [{'color': '#999999', 'title': title, 'text': text + f'\n\n⏱ {fmt_t(PERM_TIMEOUT)}以内に回答がなかったため、自動的に「拒否」しました。'}]}})
            except Exception as e: log.warning('timeout edit failed %s', e)
            return None
        finally:
            self.pending.pop(rid, None)

    async def on_permission(self, p):
        s = self.acp.sessions_by_id.get(p.get('sessionId')); t = s.turn if s else None
        opts = p.get('options', [])
        if not t:
            log.warning('permission request without active turn -> reject'); return self._reject(opts)
        tc = p.get('toolCall', {}); info = dict(t.tools.get(tc.get('toolCallId'), {}))
        raw = info.get('rawInput') or tc.get('rawInput') or {}
        detail = raw.get('command') or raw.get('file_path') or raw.get('url') or (jdump(raw) if raw else '')
        kind = info.get('kind') or tc.get('kind') or ''
        rule = (tc.get('_meta') or {}).get('cognition.ai/permissionRule', '')
        title_ = info.get('title') or tc.get('title') or '操作'
        text = f'**{title_}**' + (f'  `{kind}`' if kind else '') + '\n```\n' + str(detail)[:1500] + '\n```'
        if rule: text += f'\nルール: `{rule}`'
        labels = {'allow_once': ('✅ 許可（今回だけ）', 'success'), 'allow_always': ('⚠️ 以後すべて許可', 'warning'),
                  'reject_once': ('⛔ 拒否', 'danger'), 'reject_always': ('⛔ 以後すべて拒否', 'danger')}
        buttons = []
        for o in opts:
            lab, st = labels.get(o.get('kind'), (o.get('name', o['optionId']), 'default'))
            if o['optionId'] == 'switch_bypass': lab = '⚠️ 以後すべて許可（bypassモードに切替）'
            buttons.append((o['optionId'], lab, st))
        chosen = await self.ask(t, 'perm', f'🔐 {AGENT_NAME}が許可を求めています', text, buttons)
        if chosen is None: return self._reject(opts)
        return {'outcome': {'outcome': 'selected', 'optionId': chosen}}
    def _reject(self, opts):
        for o in opts:
            if o.get('kind') == 'reject_once': return {'outcome': {'outcome': 'selected', 'optionId': o['optionId']}}
        return {'outcome': {'outcome': 'cancelled'}}

    async def on_elicitation(self, p):
        s = self.acp.sessions_by_id.get(p.get('sessionId')); t = s.turn if s else None
        if not t: return {'action': 'cancel'}
        schema = p.get('requestedSchema', {}); props = schema.get('properties', {}); allow_other = (p.get('_meta') or {}).get('cognition.ai/allowOther', False)
        answers = {}
        for name, prop in props.items():
            q = prop.get('description') or prop.get('title') or p.get('message') or name
            choices = []
            if prop.get('oneOf'): choices = [(c['const'], c.get('title', str(c['const']))) for c in prop['oneOf']]
            elif prop.get('enum'): choices = [(v, str(v)) for v in prop['enum']]
            elif prop.get('type') == 'boolean': choices = [(True, 'はい'), (False, 'いいえ')]
            elif prop.get('type') == 'array':
                it = prop.get('items', {}); lst = it.get('anyOf') or it.get('oneOf') or []
                choices = [(c['const'], c.get('title', str(c['const']))) for c in lst] or [(v, str(v)) for v in it.get('enum', [])]
            multi = prop.get('type') == 'array'
            buttons = [(('v', i), lab, 'primary') for i, (_, lab) in enumerate(choices)]
            free = allow_other or not choices
            if free: buttons.append((('free', 0), '✏️ 自由入力（このスレッドに返信）', 'default'))
            buttons.append((('cancel', 0), '✖ キャンセル', 'danger'))
            chosen = await self.ask(t, 'ask', f'❓ {AGENT_NAME}からの質問', f'**{q}**', buttons, color='#1E90FF')
            if chosen is None or chosen[0] == 'cancel': return {'action': 'cancel'}
            if chosen[0] == 'free':
                await self.mm.post(t.channel_id, t.root_id, f'@{t.requester_name} このスレッドに返信して回答してください（{fmt_t(PERM_TIMEOUT)}以内）。')
                s.text_waiter = self.loop.create_future()
                try: txt = await asyncio.wait_for(s.text_waiter, PERM_TIMEOUT)
                except asyncio.TimeoutError: return {'action': 'cancel'}
                finally: s.text_waiter = None
                val = txt
            else:
                val = choices[chosen[1]][0]
            answers[name] = [val] if multi else val
        return {'action': 'accept', 'content': answers}

    # ---------- action endpoint ----------
    async def action(self, req):
        try: d = await req.json()
        except Exception: return web.json_response({}, status=400)
        ctx = d.get('context') or {}; pend = self.pending.get(ctx.get('rid', ''))
        uid = d.get('user_id'); uname = d.get('user_name', '')
        if not pend or pend.closed or not hmac.compare_digest(str(ctx.get('tok', '')), pend.token) or d.get('post_id') != pend.post_id:
            return web.json_response({'ephemeral_text': 'この確認はすでに終了しているか、無効です。'})
        if uid != pend.requester_id:
            log.warning('action by non-requester %s ignored', uname)
            return web.json_response({'ephemeral_text': 'この操作はメッセージを送った本人だけが選べます。'})
        value, label = pend.opts.get(ctx.get('opt'), (None, None))
        if label is None: return web.json_response({'ephemeral_text': '無効な選択肢です。'})
        if pend.fut.done() or pend.fut.cancelled(): return web.json_response({'ephemeral_text': 'すでに回答済みです。'})
        pend.fut.set_result(value)
        ts = time.strftime('%H:%M:%S')
        log.info('%s answered %s: %s', uname, pend.kind, label)
        color = '#2E8B57' if 'success' in label or '許可' in label or pend.kind == 'ask' else '#B22222'
        return web.json_response({'update': {'message': f'@{uname} が選択しました: {label}',
            'props': {'attachments': [{'color': color, 'title': pend.title, 'text': pend.text + f'\n\n**→ {label}**（@{uname}、{ts}）'}]}}})

    # ---------- message handling ----------
    async def handle_post(self, post, data):
        pid = post['id']
        if pid in self.seen: return
        self.seen.add(pid)
        if len(self.seen) > 5000: self.seen = set(list(self.seen)[-1000:])
        uid = post['user_id']
        if uid == self.mm.bot_id or post.get('type', '').startswith('system_'): return
        user = await self.mm.user(uid)
        if user.get('is_bot') or (post.get('props') or {}).get('from_bot') or (post.get('props') or {}).get('from_webhook'): return
        ch_id = post['channel_id']; root = post.get('root_id') or ''
        msg = post.get('message', ''); thread = root or pid
        is_dm = data.get('channel_type') == 'D'
        key = self.session_key(ch_id, thread, is_dm)
        sess = self.acp.sessions.get(key)
        # free-text answer to an elicitation
        if sess and sess.text_waiter and not sess.text_waiter.done() and sess.turn and uid == sess.turn.requester_id and root:
            sess.text_waiter.set_result(msg); return
        mentions = json.loads(data.get('mentions') or '[]')
        pat = re.compile(r'(?<![\w.@-])@' + re.escape(BOT_NAME) + r'\b', re.I)
        direct = data.get('channel_type') == 'D'
        mentioned = self.mm.bot_id in mentions or bool(pat.search(msg))
        known = sess is not None or self.acp.map_get(key) is not None
        follow = CONTINUE_THREAD and bool(root) and known and not [m for m in mentions if m != self.mm.bot_id]
        if not (mentioned or direct or follow): return
        text = pat.sub('', msg).strip() or msg
        asyncio.ensure_future(self.run_turn(key, ch_id, thread, uid, user['username'], text, pid, is_dm=is_dm, is_reply=bool(root)))

    def write_turn_state(self, turn, sid):
        """One state file per ACP session (concurrent turns in different threads must not clobber each other)."""
        try:
            os.makedirs(TURN_STATES, exist_ok=True)
            path = f'{TURN_STATES}/{sid}.json'
            with open(path + '.tmp', 'w') as f:
                json.dump({'sid': sid, 'channel_id': turn.channel_id, 'root_id': turn.root_id, 'post_id': turn.post_id,
                           'requester_id': turn.requester_id, 'requester_name': turn.requester_name, 'mcp_id': turn.mcp_id, 'ts': time.time()}, f)
            os.replace(path + '.tmp', path)
        except Exception as e: log.warning('turn state write failed %s', e)
    def clear_turn_state(self, sid):
        try: os.remove(f'{TURN_STATES}/{sid}.json')
        except FileNotFoundError: pass

    # ---------- per-turn <context> window ----------
    @staticmethod
    def _is_card(p):
        atts = (p.get('props') or {}).get('attachments') or []
        return any(a.get('actions') is not None for a in atts)
    def _visible(self, p):
        return (not p.get('delete_at') and not p.get('type', '').startswith('system_') and not self._is_card(p)
                and not (p.get('props') or {}).get('agent_status') and (p.get('message') or '').strip())
    async def _uname(self, uid):
        try: return (await self.mm.user(uid))['username']
        except Exception: return uid[:6]
    async def _fmt(self, p):
        msg = (p.get('message') or '').strip().replace('<', '‹').replace('>', '›')
        if len(msg) > 1500: msg = msg[:1500] + ' …(truncated)'
        msg = msg.replace('\n', '\n    ')
        t = time.strftime('%m-%d %H:%M', time.localtime(p['create_at'] / 1000))
        return f"[{t} JST] {await self._uname(p['user_id'])} (post {p['id']}): {msg}"

    # ---------- rolling summary ----------
    def _sum_path(self, ch_id, wkey): return f'{SUMMARY_DIR}/{ch_id}_{wkey}.json'
    def sum_load(self, ch_id, wkey):
        try: return json.load(open(self._sum_path(ch_id, wkey)))
        except Exception: return None
    def sum_save(self, ch_id, wkey, d):
        os.makedirs(SUMMARY_DIR, exist_ok=True)
        p = self._sum_path(ch_id, wkey)
        with open(p + '.tmp', 'w') as f: json.dump(d, f, ensure_ascii=False)
        os.replace(p + '.tmp', p)

    async def llm_summarize(self, prev_summary, posts_text):
        """Cheap throwaway call: a tool-less ACP session of the same agent in an empty scratch dir (same login, no extra keys). Uses summary_mode from the agent config if set."""
        os.makedirs(SUMMARY_WORKDIR, exist_ok=True)
        prompt = ('あなたは会話ログの要約器です。ツールは使わず、テキストだけで答えてください。\n'
                  '下の「これまでの要約」（空の場合あり）と「新しく古くなった投稿」を統合して、更新後の要約を日本語で書いてください。\n'
                  f'要件: {SUMMARY_MAX_CHARS}文字以内。事実・数値・固有名詞・決定事項・未解決の質問・依頼の経緯を優先して残し、雑談は削る。'
                  '重要な項目には元の投稿ID（post xxxx）を括弧で添える。要約本文だけを出力し、前置きや見出しは不要。\n\n'
                  f'<previous_summary>\n{prev_summary or "(なし)"}\n</previous_summary>\n\n<new_posts>\n{posts_text}\n</new_posts>')
        await self.acp.ensure()
        r = await self.acp.request('session/new', {'cwd': SUMMARY_WORKDIR, 'mcpServers': []}, timeout=60)
        sid = r['sessionId']; ss = Session(sid, ('summarizer', sid)); ss.collector = []
        self.acp.sessions_by_id[sid] = ss
        try:
            if AGENT['summary_mode']:
                try: await self.acp.request('session/set_mode', {'sessionId': sid, 'modeId': AGENT['summary_mode']}, timeout=20)
                except Exception as e: log.info('summarizer set_mode failed (continuing): %s', str(e)[:100])
            await self.acp.request('session/prompt', {'sessionId': sid, 'prompt': [{'type': 'text', 'text': prompt}]}, timeout=SUMMARY_TIMEOUT)
            out = ''.join(ss.collector).strip()
        finally:
            self.acp.sessions_by_id.pop(sid, None)
            for meth in ('session/close', 'session/delete'):
                try: await self.acp.request(meth, {'sessionId': sid}, timeout=10); break
                except Exception: pass
        if not out: raise RuntimeError('empty summary')
        return out[:SUMMARY_MAX_CHARS * 2]

    async def update_summary(self, ch_id, wkey, gap_posts):
        """Incremental: previous summary + newly aged-out posts -> new summary (chunked if the input is large)."""
        lock = self.sum_locks.setdefault((ch_id, wkey), asyncio.Lock())
        async with lock:
            cur = self.sum_load(ch_id, wkey) or {'summary': '', 'covered_until': None, 'n': 0}
            cu = tuple(cur['covered_until']) if cur.get('covered_until') else None
            todo = [p for p in gap_posts if cu is None or (p['create_at'], p['id']) > cu]
            if not todo: return cur
            lines = [(p, (await self._fmt(p))) for p in todo]
            chunks, chunk, size = [], [], 0
            for p, l in lines:
                if chunk and size + len(l) > SUMMARY_INPUT_MAX_CHARS:
                    chunks.append(chunk); chunk, size = [], 0
                chunk.append((p, l)); size += len(l)
            if chunk: chunks.append(chunk)
            self.active_turns += 1
            try:
                for ch_chunk in chunks:
                    summ = await self.llm_summarize(cur.get('summary', ''), '\n'.join(l for _, l in ch_chunk))
                    last = ch_chunk[-1][0]
                    cur = {'summary': summ, 'covered_until': [last['create_at'], last['id']],
                           'n': cur.get('n', 0) + len(ch_chunk), 'updated': time.time()}
                    self.sum_save(ch_id, wkey, cur)
                    log.info('summary updated for %s/%s: +%d posts (total %d), %d chars', ch_id[:6], wkey[:6], len(ch_chunk), cur['n'], len(summ))
            finally:
                self.active_turns -= 1
            return cur

    def _raw_window(self, posts):
        """Newest-first fill up to CONTEXT_MESSAGE_LIMIT posts and CONTEXT_MAX_CHARS chars (at least 1). Returns (raw_oldest_first, older_posts)."""
        if CONTEXT_MESSAGE_LIMIT <= 0: return [], posts
        out, total = [], 0
        for p in reversed(posts):
            l = min(len((p.get('message') or '')), 1500) + 60
            if out and (len(out) >= CONTEXT_MESSAGE_LIMIT or total + l > CONTEXT_MAX_CHARS): break
            out.append(p); total += l
        out.reverse()
        older = posts[:len(posts) - len(out)]
        return out, older

    async def _fetch_posts(self, scope, ch_id, thread, post_id, is_dm, is_reply):
        if scope == 'thread' or (is_dm and is_reply):
            d = await self.mm.call('GET', f'/posts/{thread}/thread')
            allp = list(d.get('posts', {}).values())
        else:   # DM top-level conversation: page through the channel (max 5 pages)
            allp = []
            for pg in range(5):
                d = await self.mm.call('GET', f'/channels/{ch_id}/posts?per_page=100&page={pg}')
                items = list(d.get('posts', {}).values())
                allp += items
                if len(items) < 100: break
        return sorted([p for p in allp if self._visible(p) and p['id'] != post_id], key=lambda p: (p['create_at'], p['id']))

    async def build_context(self, key, sess, ch_id, thread, post_id, is_dm, is_reply):
        """Framed <context>: channel info, optional <summary> of older history (fresh sessions), raw recent posts not yet delivered."""
        try: ch = await self.mm.call('GET', f'/channels/{ch_id}')
        except Exception: ch = {}
        scope = 'dm' if is_dm else ('thread' if is_reply else 'channel')
        sess_scope = 'dm' if is_dm else ('channel' if SESSION_POLICY == 'channel' else 'thread')
        cname = ch.get('display_name') or ch.get('name') or ch_id
        lines = [f'Scope: {scope}', f'Session scope: {sess_scope}', f'Channel: {cname} ({ch_id})']
        for fld, label in (('purpose', 'Purpose'), ('header', 'Header')):
            v = (ch.get(fld) or '').strip().replace('<', '‹').replace('>', '›')
            if v: lines.append(f'{label}: {v[:300]}')
        if scope == 'thread' or (is_reply and is_dm):
            lines.append(f'Thread root: {thread}')
        lines.append(f'Triggering post: {post_id}')

        posts = []
        want_history = CONTEXT_MESSAGE_LIMIT > 0 and CONTEXT_MODE != 'off' and (scope != 'channel')
        if want_history:
            try: posts = await self._fetch_posts(scope, ch_id, thread, post_id, is_dm, is_reply)
            except Exception as e: log.warning('context fetch failed %s', e)
        window_key = thread if (scope == 'thread' or is_reply) else '*channel'
        sum_key = thread if (scope == 'thread' or (is_dm and is_reply)) else ('dm' if is_dm else '*channel')
        delivered = (self.acp.st_get(key).get('delivered') or {}).get(window_key)
        fresh = not delivered
        summary_text = None; covered = 0
        had_seen = False
        if fresh:
            raw, older = self._raw_window(posts)
            if SUMMARY_ENABLED and older:
                cur = self.sum_load(ch_id, sum_key) or {}
                cu = tuple(cur['covered_until']) if cur.get('covered_until') else None
                gap = [p for p in older if cu is None or (p['create_at'], p['id']) > cu]
                if gap and len(gap) < SUMMARY_MIN_POSTS and cur.get('summary'):
                    raw = gap + raw; gap = []          # a few uncovered posts: just send them raw
                elif gap:
                    try: cur = await self.update_summary(ch_id, sum_key, older)
                    except Exception as e:
                        log.warning('summary update failed (%s); sending raw window only', str(e)[:150])
                if cur.get('summary'):
                    summary_text = cur['summary'].replace('<', '‹').replace('>', '›'); covered = cur.get('n', 0)
            shown, truncated = raw, bool(older)
        else:
            dc, did = delivered
            idx = next((i for i, p in enumerate(posts) if (p['create_at'], p['id']) > (dc, did)), len(posts))
            had_seen = idx > 0
            unseen = posts[idx:]
            shown, omitted = self._raw_window(unseen)
            truncated = bool(omitted)
        if scope == 'channel':
            hint = 'Hint: no earlier messages are included for a new top-level mention. Use the read_channel tool (MCP server "mattermost") for recent channel messages if needed.'
        elif shown or summary_text:
            hint = 'Context included below.'
            if summary_text: hint += ' Older history is condensed in <summary>.'
            elif truncated: hint += ' (truncated: older posts omitted)'
            hint += ' Exact originals: use the read_thread tool (MCP server "mattermost")' + (' / read_channel' if is_dm else '') + '.'
        elif had_seen:
            hint = 'No new messages since the last turn; earlier context is already available in this session. Use read_thread to re-read it.'
        else:
            hint = 'No earlier messages. Use read_thread to fetch the thread if needed.'
        lines.append(hint)
        if ACK_TEXT_HINT:
            lines.append('Ack rule: if this request needs long work (several tool calls / >30s), your FIRST action must be calling the post_message tool '
                         '(MCP "mattermost") with a one-line note of your first step, before any other tool; quick answers: reply directly, no post_message.')
        if summary_text:
            lines.append(f'<summary>\n(Auto-generated summary of {covered} older posts in this conversation; may omit details)\n{summary_text}\n</summary>')
        if shown:
            lines.append('--- recent messages (oldest first) ---')
            if truncated and not summary_text: lines.append('[... older posts omitted ...]')
            for p in shown: lines.append(await self._fmt(p))
        body = '\n'.join(lines)
        try:
            tp = await self.mm.call('GET', f'/posts/{post_id}')
            prev = (self.acp.st_get(key).get('delivered') or {}).get(window_key)
            cand = [tp['create_at'], tp['id']]
            if not prev or tuple(cand) > tuple(prev):
                self.acp.st_update(key, delivered={window_key: cand})
        except Exception as e:
            log.warning('delivery marker failed %s', e)
        log.info('context for %s: scope=%s fresh=%s raw=%d summary=%s truncated=%s', key, scope, fresh, len(shown), bool(summary_text), truncated)
        turn_sum = (ch_id, sum_key) if want_history else None
        return '<context>\n' + body + '\n</context>', window_key, turn_sum

    async def bg_refresh_summary(self, ch_id, thread, post_id, scope, is_dm, is_reply, sum_key):
        """After a turn: if enough posts aged out of the raw window, update the summary in the background (cheap rollover later)."""
        if not SUMMARY_ENABLED: return
        try:
            posts = await self._fetch_posts(scope, ch_id, thread, None, is_dm, is_reply)
            raw, older = self._raw_window(posts)
            if not older: return
            cur = self.sum_load(ch_id, sum_key) or {}
            cu = tuple(cur['covered_until']) if cur.get('covered_until') else None
            gap = [p for p in older if cu is None or (p['create_at'], p['id']) > cu]
            if len(gap) >= SUMMARY_MIN_POSTS:
                await self.update_summary(ch_id, sum_key, older)
        except Exception as e:
            log.warning('background summary refresh failed: %s', str(e)[:150])

    # ---------- steering: per-key queue, interrupt, concurrency cap ----------
    async def react(self, post_id, emoji, add=True):
        if not post_id: return
        log.info('bridge reaction %s :%s: on post %s', 'add' if add else 'remove', emoji, post_id[:6])
        try:
            if add: await self.mm.call('POST', '/reactions', {'user_id': self.mm.bot_id, 'post_id': post_id, 'emoji_name': emoji})
            else: await self.mm.call('DELETE', f'/users/{self.mm.bot_id}/posts/{post_id}/reactions/{emoji}')
        except Exception as e: log.debug('reaction %s %s failed: %s', emoji, post_id, str(e)[:80])
    async def react_many(self, ids, emoji, add=True):
        await asyncio.gather(*[self.react(i, emoji, add) for i in ids])

    async def submit(self, key, item):
        """Entry point for every trigger. Idle key -> start a turn; busy key -> interrupt (redirect) or queue (follow-up)."""
        ks = self.ks.setdefault(key, KeyState())
        item.setdefault('post_ids', [item['post_id']] if item.get('post_id') else [])
        cur = ks.cur
        if ks.running and cur and STEER_INTERRUPT and not item.get('reaction') and item.get('uid') == cur.requester:
            kind = classify_steer(item['text'])
            if kind:
                await self.interrupt(ks, key, kind, item); return
        ks.queue.append(item)
        if ks.running:
            item['hourglass'] = True
            await self.react_many(item['post_ids'], 'hourglass_flowing_sand', True)
            log.info('queued follow-up for %s (queue=%d)', key, len(ks.queue))
            return
        ks.running = True
        asyncio.ensure_future(self.drain(key, ks))

    async def interrupt(self, ks, key, kind, item):
        typ, body = kind; cur = ks.cur
        log.info('interrupt (%s) for %s by @%s: %r', typ, key, item.get('uname'), item['text'][:60])
        cur.interrupted = True; cur.stop_only = (typ == 'stop')
        if typ == 'steer':
            it = dict(item); it['text'] = body; it['steer'] = True
            ks.queue.insert(0, it)
        elif item.get('post_ids'):
            await self.react_many(item['post_ids'], 'stop_button', True)
        await self.cancel_cur(ks)

    async def cancel_cur(self, ks):
        cur = ks.cur
        if not cur or not cur.sess: return
        if cur.turn and cur.turn.pends:
            await self.close_cards(cur.turn.pends, '⏹ 中断されました。')
        tw = cur.sess.text_waiter
        if tw and not tw.done(): tw.set_exception(asyncio.TimeoutError())
        self.acp.notify('session/cancel', {'sessionId': cur.sess.sid})

    async def drain(self, key, ks):
        try:
            while ks.queue:
                first = ks.queue.pop(0); items = [first]
                if STEER_BATCH and not first.get('reaction'):
                    while ks.queue and not ks.queue[0].get('reaction'):
                        items.append(ks.queue.pop(0))
                item = self.merge_items(items, ks.last_cancelled)
                ks.last_cancelled = False
                if self.sem.locked():
                    await self.react_many(item['post_ids'], 'hourglass_flowing_sand', True); item['hourglass'] = True
                    log.info('waiting for a free slot (MAX_CONCURRENT=%d) for %s', MAX_CONCURRENT, key)
                async with self.sem:
                    if item.get('hourglass'): await self.react_many(item['post_ids'], 'hourglass_flowing_sand', False)
                    try: await self._run_turn(key, ks, item)
                    except Exception: log.exception('turn crashed')
        finally:
            ks.running = False; ks.cur = None

    @staticmethod
    def merge_items(items, last_cancelled):
        first = items[0]
        if len(items) == 1:
            it = dict(first)
        else:
            lines = '\n'.join(f"- @{i['uname']}: {i['text']}" for i in items)
            it = dict(items[-1]); it['text'] = f'作業中に届いた追加メッセージ（{len(items)}件、古い順）:\n{lines}'
            it['post_ids'] = [p for i in items for p in i.get('post_ids', [])]
            it['hourglass'] = any(i.get('hourglass') for i in items)
        it['hourglass'] = it.get('hourglass') or any(i.get('hourglass') for i in items)
        it['note'] = INTERRUPT_NOTE if (first.get('steer') and last_cancelled) else ''
        return it

    async def run_turn(self, key, ch_id, thread, uid, uname, text, post_id=None, is_dm=False, is_reply=False, reaction=None):
        await self.submit(key, {'ch_id': ch_id, 'thread': thread, 'uid': uid, 'uname': uname, 'text': text, 'post_id': post_id,
                                'is_dm': is_dm, 'is_reply': is_reply, 'reaction': bool(reaction)})

    async def _run_turn(self, key, ks, item):
        ack = ACK_REACTIONS and not item.get('reaction')
        if ack: await self.react_many(item['post_ids'], 'eyes', True)
        outcome = 'error'
        try: outcome = await self._turn_core(key, ks, item)
        finally:
            ks.cur = None
            if ack:
                await self.react_many(item['post_ids'], 'eyes', False)
                log.info('turn outcome=%s ack=%s post_ids=%s', outcome, ack, [p[:6] for p in item['post_ids']])
                # a text reply (or ack text) already signals completion; only mark turns that ended without any text
                em = {'ok': None, 'silent': 'white_check_mark', 'interrupted': 'stop_button'}.get(outcome, 'warning')
                if em: await self.react_many(item['post_ids'], em, True)

    LABELS = {'read': '読み取り中', 'edit': '編集中', 'delete': '削除中', 'move': '移動中', 'search': '検索中', 'execute': '実行中',
              'think': '考え中', 'fetch': '取得中'}
    def start_status(self, turn, ch_id, thread):
        st = {'pid': None, 'stop': False}
        async def loop():
            last = 0
            try:
                while True:
                    await asyncio.sleep(3)
                    if not turn.active_tools: continue
                    el = time.time() - turn.started
                    if el < (STATUS_DELAY_ACKED if (turn.acked or (turn.mcp_id and os.path.exists(f'{R}/data/acks/{turn.mcp_id}'))) else STATUS_DELAY): continue
                    if time.time() - last < STATUS_INTERVAL: continue
                    kind, title = list(turn.active_tools.values())[-1]
                    if any(not p.closed and not p.fut.done() for p in turn.pends): self_label = '🔐 承認待ち（上のカードのボタンを押してください）'
                    else: self_label = None
                    txt = (f'⚙️ {self_label or self.LABELS.get(kind, "作業中") + "… `" + (title or "").replace(chr(96), "")[:70] + "`"}  （{int(el)}秒経過）\n'
                           '_追加メッセージは作業後に届けます ／ 「待って」で中断 ／ 🛑 リアクションで停止_')
                    last = time.time()
                    if st['pid'] is None:
                        d = await self.mm.post(ch_id, thread, txt, {'agent_status': True}); st['pid'] = d['id']
                    else:
                        await self.mm.call('PUT', f"/posts/{st['pid']}/patch", {'message': txt})
            except asyncio.CancelledError: raise
            except Exception as e: log.warning('status loop error: %s', str(e)[:120])
        st['task'] = asyncio.ensure_future(loop()) if STATUS_POST else None
        return st
    async def stop_status(self, st):
        if not st or st.get('stop'): return
        st['stop'] = True
        if st.get('task'):
            st['task'].cancel()
            await asyncio.gather(st['task'], return_exceptions=True)
        if st.get('pid'):
            try: await self.mm.call('DELETE', f"/posts/{st['pid']}")
            except Exception as e: log.debug('status delete failed %s', e)

    async def _turn_core(self, key, ks, item):
        ch_id = item['ch_id']; thread = item['thread']; uid = item['uid']; uname = item['uname']; text = item['text']
        post_id = item.get('post_id'); is_dm = item['is_dm']; is_reply = item['is_reply']
        t0 = time.time()
        cur = Cur(uid); ks.cur = cur; status = None

        async def tl():
            while True:
                await self.mm.typing(ch_id, thread); await asyncio.sleep(4)
        typing = asyncio.ensure_future(tl())
        err = None
        for attempt in (0, 1):
            sess = None; turn = None; status = None
            try:
                sess = await self.acp.get_session(key)
                sess.loading = False
                turn = Turn(ch_id, thread, uid, uname); turn.post_id = post_id or thread; turn.mcp_id = sess.mcp_id; sess.turn = turn
                try: os.remove(f'{R}/data/acks/{sess.mcp_id}')
                except (FileNotFoundError, OSError): pass
                cur.sess = sess; cur.turn = turn; status = self.start_status(turn, ch_id, thread)
                self.write_turn_state(turn, sess.sid)
                self.active_turns += 1
                self.acp.last_activity = time.monotonic()
                log.info('prompt from @%s in %s (attempt %d): %s', uname, key, attempt + 1, text[:80].replace('\n', ' '))
                try:
                    ctx, wkey, turn_sum = await self.build_context(key, sess, ch_id, thread, post_id or thread, is_dm, is_reply)
                except BaseException:
                    self.active_turns -= 1; raise
                send_text = ctx + '\n\n' + item.get('note', '') + '<message>\n' + text.replace('<', '‹').replace('>', '›') + '\n</message>'
                if not getattr(sess, 'hinted', False):
                    sess.hinted = True
                    send_text += SYSTEM_HINT
                if PROMPT_DEBUG:
                    with open(f'{R}/logs/prompts.log', 'a') as f:
                        f.write(f"===== {time.strftime('%F %T')} key={key} sid={sess.sid} attempt={attempt + 1}\n{send_text}\n")
                r = None
                if cur.interrupted:
                    self.active_turns -= 1; r = {'stopReason': 'cancelled'}
                else:
                    try:
                        r = await self.acp.request('session/prompt', {'sessionId': sess.sid, 'prompt': [{'type': 'text', 'text': send_text}]}, timeout=PROMPT_TIMEOUT)
                    except asyncio.TimeoutError:
                        self.acp.notify('session/cancel', {'sessionId': sess.sid})
                        raise PromptTimeout(f'タイムアウト（{PROMPT_TIMEOUT // 60}分）')
                    except Exception:
                        if not cur.interrupted: raise
                        r = {'stopReason': 'cancelled'}
                    finally:
                        self.active_turns -= 1
                        self.acp.last_activity = time.monotonic()
                await self.stop_status(status)
                if (r or {}).get('stopReason') == 'cancelled':
                    cur.cancelled = True; ks.last_cancelled = True
                    typing.cancel()
                    log.info('turn cancelled (%.1fs, partial %d chars discarded, stop_only=%s)', time.time() - t0, len(''.join(turn.chunks)), cur.stop_only)
                    if cur.stop_only:
                        try: await self.mm.post(ch_id, thread, '⏹ 中断しました。')
                        except Exception: pass
                    self.acp.st_update(key, turns=sess.turns + 1, chars=self.acp.st_get(key).get('chars', 0) + len(send_text))
                    sess.turns += 1; sess.turn = None; self.clear_turn_state(sess.sid)
                    return 'interrupted'
                reply = ''.join(turn.chunks).strip()
                if not reply and (r or {}).get('stopReason') not in (None, 'end_turn'): reply = f'（停止理由: {r.get("stopReason")}）'
                typing.cancel()
                suppress = suppress_reason(reply, turn.reacted)
                if suppress:
                    log.info('reply suppressed (%s): %r', suppress, reply[:80])
                else:
                    last = await self.mm.post_long(ch_id, thread, reply)
                    log.info('replied (%d chars, %.1fs)', len(reply), time.time() - t0)
                    try:   # the session itself wrote this reply: do not deliver it again as "new context"
                        prev = (self.acp.st_get(key).get('delivered') or {}).get(wkey)
                        if last and prev and (last['create_at'], last['id']) > tuple(prev):
                            self.acp.st_update(key, delivered={wkey: [last['create_at'], last['id']]})
                    except Exception: pass
                sess.turns += 1
                self.acp.st_update(key, turns=sess.turns, chars=self.acp.st_get(key).get('chars', 0) + len(send_text) + len(reply))
                if turn_sum:
                    sc = 'dm' if is_dm else ('thread' if is_reply else 'channel')
                    asyncio.ensure_future(self.bg_refresh_summary(ch_id, thread, post_id, sc, is_dm, is_reply, turn_sum[1]))
                sess.turn = None
                self.clear_turn_state(sess.sid)
                acked = turn.acked or bool(turn.mcp_id and os.path.exists(f'{R}/data/acks/{turn.mcp_id}'))
                return 'silent' if (suppress and not acked) else 'ok'
            except Exception as e:
                err = e
                await self.stop_status(status)
                if sess: sess.turn = None; self.clear_turn_state(sess.sid)
                if attempt == 0 and is_stale_error(e):
                    log.warning('stale/broken ACP agent detected (%s) -> recycle and retry once', str(e)[:120])
                    if turn and turn.pends:
                        await self.close_cards(turn.pends, f'⚠️ {AGENT_NAME}との接続が切れたため、この確認は無効になりました。')
                    try:
                        await self.acp.recycle(str(e)[:120])
                        continue
                    except Exception as e2:
                        err = e2
                break
        log.error('turn failed: %s', str(err)[:300])
        typing.cancel()
        try: await self.mm.post(ch_id, thread, f'⚠️ エラーで応答できませんでした: {str(err)[:300]}')
        except Exception: pass
        return 'error'

    # ---------- human reaction on a bot post -> wake the agent ----------
    async def handle_reaction(self, data):
        try: rx = json.loads(data['reaction'])
        except Exception: return
        if rx.get('user_id') == self.mm.bot_id: return
        post = await self.mm.call('GET', f"/posts/{rx['post_id']}")
        if STEER_INTERRUPT and rx.get('emoji_name') in STOP_EMOJIS:
            try: ch = await self.mm.call('GET', f"/channels/{post['channel_id']}")
            except Exception: ch = {}
            k = self.session_key(post['channel_id'], post.get('root_id') or post['id'], ch.get('type') == 'D')
            ks = self.ks.get(k)
            if ks and ks.running and ks.cur and rx['user_id'] == ks.cur.requester:
                log.info('stop reaction by requester on post %s -> cancel %s', post['id'], k)
                await self.interrupt(ks, k, ('stop', ''), {'uname': 'reaction', 'text': ':' + rx['emoji_name'] + ':', 'post_ids': []}); return
        if post.get('user_id') != self.mm.bot_id or post.get('delete_at'): return
        user = await self.mm.user(rx['user_id'])
        if user.get('is_bot'): return
        pid = post['id']
        buf = self.rx_buf.setdefault(pid, {'items': [], 'post': post, 'task': None})
        buf['items'].append((user['username'], rx.get('emoji_name', '')))
        if buf['task'] is None or buf['task'].done():
            buf['task'] = asyncio.ensure_future(self._flush_reactions(pid))

    async def _flush_reactions(self, pid):
        await asyncio.sleep(REACTION_DEBOUNCE)
        buf = self.rx_buf.pop(pid, None)
        if not buf: return
        post = buf['post']
        ch_id = post['channel_id']; thread = post.get('root_id') or pid
        try: ch = await self.mm.call('GET', f'/channels/{ch_id}')
        except Exception: ch = {}
        is_dm = ch.get('type') == 'D'
        key = self.session_key(ch_id, thread, is_dm)
        excerpt = (post.get('message') or '').strip().replace('\n', ' ')
        if len(excerpt) > 200: excerpt = excerpt[:200] + '…'
        parts = ', '.join(f'@{u} reacted :{e}:' for u, e in buf['items'])
        prompt = (f'[reaction event] {parts} to your message (post {pid}): "{excerpt}"\n'
                  'Decide if any action or reply is needed. Reply only if necessary; otherwise call no tools and output exactly NO_REPLY. '
                  'If a reaction back is enough, use add_reaction and output NO_REPLY.\n'
                  'Emoji hints: 👍/✅ (+1/white_check_mark) = OK / approved, proceed; 👀 (eyes) = please look deeper; '
                  '❌/👎 (x/-1) = wrong, redo; ❓ (question) = please explain.')
        uname = buf['items'][-1][0]
        uid = None
        try: uid = (await self.mm.call('GET', f'/users/username/{uname}'))['id']
        except Exception: pass
        log.info('reaction trigger on post %s: %s', pid, parts)
        await self.run_turn(key, ch_id, thread, uid or '', uname, prompt, post_id=pid, is_dm=is_dm, is_reply=True, reaction=True)

    async def close_cards(self, pends, note):
        for pend in list(pends):
            if pend.post_id and not pend.closed:
                pend.closed = True
                if not pend.fut.done(): pend.fut.cancel()
                try:
                    await self.mm.call('PUT', f'/posts/{pend.post_id}/patch', {'message': note,
                        'props': {'attachments': [{'color': '#999999', 'title': pend.title, 'text': pend.text + '\n\n' + note}]}})
                except Exception as e: log.warning('card close failed %s', e)
    async def close_pending_cards(self, note):
        await self.close_cards(list(self.pending.values()), note)

    async def watchdog(self):
        """Recycle the ACP agent when idle > IDLE_RECYCLE, or when the box slept (wall clock jumped vs monotonic clock)."""
        lw, lm = time.time(), time.monotonic()
        slept = 0
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            w, m = time.time(), time.monotonic()
            jump = (w - lw) - (m - lm); lw, lm = w, m
            if jump > SLEEP_JUMP: slept = max(slept, jump)   # remembered until we can recycle safely
            if not self.acp.p: slept = 0; continue
            if self.active_turns or self.pending or any(k.running for k in self.ks.values()): continue
            idle = m - self.acp.last_activity
            if slept:
                reason = f'sleep detected (clock jump {int(slept)}s)'; slept = 0
            elif idle > IDLE_RECYCLE:
                reason = f'idle {int(idle)}s'
            else:
                continue
            try: await self.acp.recycle(reason)
            except Exception as e: log.warning('recycle failed %s', e)

    async def ws_loop(self):
        wsurl = MM.replace('http', 'ws') + '/api/v4/websocket'
        back = 1
        while True:
            try:
                async with self.mm.s.ws_connect(wsurl, headers={'Origin': SITE}, heartbeat=20) as ws:
                    await ws.send_json({'seq': 1, 'action': 'authentication_challenge', 'data': {'token': TOKEN}})
                    log.info('websocket connected'); back = 1
                    async for m in ws:
                        if m.type != aiohttp.WSMsgType.TEXT: continue
                        ev = json.loads(m.data)
                        if ev.get('event') == 'posted':
                            d = ev['data']; post = json.loads(d['post'])
                            asyncio.ensure_future(self.safe(self.handle_post(post, d)))
                        elif ev.get('event') == 'reaction_added' and REACTION_TRIGGER:
                            asyncio.ensure_future(self.safe(self.handle_reaction(ev['data'])))
            except Exception as e:
                log.warning('ws error: %s', e)
            await asyncio.sleep(back); back = min(back * 2, 30)
    async def safe(self, c):
        try: await c
        except Exception: log.exception('handler error')

    async def main(self):
        self.loop = asyncio.get_event_loop()
        await self.mm.start()
        app = web.Application(); app.router.add_post('/action', self.action)
        app.router.add_get('/health', lambda r: web.Response(text='ok'))
        runner = web.AppRunner(app); await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', ACTION_PORT).start()
        log.info('action endpoint on %s', ACTION_URL)
        asyncio.ensure_future(self.watchdog())
        await self.ws_loop()


if __name__ == '__main__':
    os.makedirs(f'{R}/logs', exist_ok=True)
    asyncio.run(Bridge().main())
