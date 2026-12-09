#!/usr/bin/env python3
"""MCP (stdio) server "mattermost": reactions + read-only context tools, acting as the Mattermost bot.

Read tools: read_thread(post_id="current"|id, limit, before), read_channel(limit, before, since),
            search_posts(terms, limit), get_user(name)
Read access is restricted to channels that BOTH the triggering user and the bot are members of.

Tools: post_message(text) (one-line ack into the current thread), add_reaction(emoji, post="current"|post_id), remove_reaction(emoji, post=...), list_custom_emoji()
The bridge writes the current turn (channel, thread root, triggering post) to data/turn-state.json; "current" = triggering post.
Targets are restricted to the current channel (and, in threads, posts are checked to belong to that channel).
"""
import sys, json, os, time, urllib.request, urllib.error

R = os.path.dirname(os.path.abspath(__file__))
MM = os.environ.get('MM_URL', 'http://127.0.0.1:8065') + '/api/v4'
STATE = os.environ.get('TURN_STATE', f'{R}/data/turn-state.json')
TOKEN = os.environ.get('MM_BOT_TOKEN') or open(os.environ.get('MM_BOT_TOKEN_FILE', f'{R}/secrets/bot.token')).read().strip()

ALIASES = {'👍': '+1', '👍🏻': '+1', '👎': '-1', '❤️': 'heart', '❤': 'heart', '👀': 'eyes', '✅': 'white_check_mark',
           '🎉': 'tada', '😄': 'smile', '😂': 'joy', '🙏': 'pray', '🚀': 'rocket', '🔥': 'fire', '❌': 'x', '🤔': 'thinking_face'}

def api(method, path, data=None):
    req = urllib.request.Request(MM + path, method=method, data=json.dumps(data).encode() if data is not None else None,
                                 headers={'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            t = r.read().decode()
            return json.loads(t) if t else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'Mattermost {method} {path} -> {e.code}: {e.read().decode()[:200]}')

BOT_ID = None
def bot_id():
    global BOT_ID
    if not BOT_ID: BOT_ID = api('GET', '/users/me')['id']
    return BOT_ID

MCP_ID = os.environ.get('MCP_ID', '')
STATES = os.environ.get('TURN_STATES', f'{R}/data/turn-states')   # one file per active turn: <acp session id>.json

def active_turns():
    out = []
    try:
        for f in os.listdir(STATES):
            if f.endswith('.json'):
                try: out.append(json.load(open(os.path.join(STATES, f))))
                except Exception: pass
    except FileNotFoundError:
        pass
    if MCP_ID:   # this MCP server belongs to one ACP session: only its own turn counts (concurrent turns elsewhere do not matter)
        mine = [t for t in out if t.get('mcp_id') == MCP_ID]
        if mine: out = mine
    if not out:   # legacy single-file state
        try: out.append(json.load(open(STATE)))
        except Exception: pass
    return out

def state():
    ts = active_turns()
    if len(ts) == 1: return ts[0]
    if not ts: return {}
    raise Ambiguous('multiple turns are running at the same time; pass the post id shown as "Triggering post" in <context> instead of "current"')

class Ambiguous(RuntimeError): pass

def norm_emoji(e):
    e = (e or '').strip()
    if e in ALIASES: return ALIASES[e]
    e = e.strip(':').strip()
    return ALIASES.get(e, e)

def _member(channel_id, user_id):
    try: api('GET', f'/channels/{channel_id}/members/{user_id}'); return True
    except Exception: return False

def allowed_channels():
    """Channels that BOTH the triggering user and the bot are members of."""
    ts = active_turns()
    if not ts: return {}
    latest = max(ts, key=lambda t: t.get('ts', 0))
    uid = latest.get('requester_id')
    chans = {}
    if not uid: return chans
    try:
        for c in api('GET', f'/users/{uid}/channels'):
            if _member(c['id'], bot_id()): chans[c['id']] = c
    except Exception: pass
    return chans

def find_turn_for_post(p):
    """Pick the active turn whose channel contains post p (prefer same thread)."""
    ts = [t for t in active_turns() if t.get('channel_id') == p.get('channel_id')]
    root = p.get('root_id') or p['id']
    for t in ts:
        if (t.get('root_id') or t.get('post_id')) == root: return t
    return ts[0] if ts else None

def resolve_post(post, thread_scope=True):
    if not post or post in ('current', 'this', 'trigger'):
        st = state()
        if not st.get('channel_id'): raise RuntimeError('no active turn')
        return st['post_id']
    p = api('GET', f'/posts/{post}')
    allowed = allowed_channels()
    if p.get('channel_id') not in allowed:
        raise RuntimeError('post is not in a channel shared by the requesting user and the bot')
    if thread_scope:
        t = find_turn_for_post(p)
        if t:
            root = t.get('root_id') or t.get('post_id')
            if (p.get('root_id') or p['id']) != root and p['id'] != t.get('post_id'):
                raise RuntimeError('post is not in the current thread')
    return post

TOOLS = [
    {'name': 'add_reaction', 'description': 'Add an emoji reaction (Mattermost スタンプ/リアクション) as the bot to a message. '
        'post="current" (default) is the message that triggered this turn. emoji: short name without colons, e.g. "+1" (👍), "eyes" (👀), '
        '"white_check_mark" (✅), "heart" (❤️), or a custom emoji name. Useful to acknowledge (👀 when starting) or mark done (✅).',
     'inputSchema': {'type': 'object', 'properties': {
         'emoji': {'type': 'string', 'description': 'Emoji short name (e.g. "+1", "eyes", "white_check_mark") or the emoji character'},
         'post': {'type': 'string', 'description': '"current" (default) or a post id in the current thread/channel'}},
         'required': ['emoji']}},
    {'name': 'remove_reaction', 'description': 'Remove the bot\'s emoji reaction from a message (post="current" by default).',
     'inputSchema': {'type': 'object', 'properties': {
         'emoji': {'type': 'string'}, 'post': {'type': 'string', 'description': '"current" (default) or a post id'}},
         'required': ['emoji']}},
    {'name': 'post_message', 'description': 'Post a SHORT text message (max 600 chars) as the bot into the thread of the current turn, immediately (before your final answer). '
        'Use ONLY as the quick acknowledgement for a request that will need long work (several tool calls / >30s): one line saying what you will do first, e.g. "まずリポジトリ構成を確認します。". '
        'Do not use it for quick answers, and do not repeat it in your final answer. Only the current thread is allowed; rate-limited.',
     'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string', 'description': 'One-line acknowledgement / status text'}}, 'required': ['text']}},
    {'name': 'read_thread', 'description': 'Read the posts of a Mattermost thread (root + replies), oldest first, as compact lines "[time JST] user (post id): text". '
        'post_id="current" (default) = the thread of the message that triggered this turn. limit = max posts (default 20, max 100). before = post id: only posts older than it (pagination). Read-only.',
     'inputSchema': {'type': 'object', 'properties': {'post_id': {'type': 'string'}, 'limit': {'type': 'integer'}, 'before': {'type': 'string'}}}},
    {'name': 'read_channel', 'description': 'Read recent posts of the current channel (top-level posts and replies), oldest first. limit default 20. before = post id for older page. since = ISO time or ms timestamp. Read-only.',
     'inputSchema': {'type': 'object', 'properties': {'limit': {'type': 'integer'}, 'before': {'type': 'string'}, 'since': {'type': 'string'}, 'channel_id': {'type': 'string'}}}},
    {'name': 'search_posts', 'description': 'Search posts by terms in channels that both the requesting user and the bot are members of. Read-only.',
     'inputSchema': {'type': 'object', 'properties': {'terms': {'type': 'string'}, 'limit': {'type': 'integer'}, 'is_or_search': {'type': 'boolean'}}, 'required': ['terms']}},
    {'name': 'get_user', 'description': 'Look up a Mattermost user by username (display name, position, bot flag). Read-only.',
     'inputSchema': {'type': 'object', 'properties': {'name': {'type': 'string'}}, 'required': ['name']}},
    {'name': 'list_custom_emoji', 'description': 'List custom emoji names available on this Mattermost server (standard emoji like +1, eyes, white_check_mark always work).',
     'inputSchema': {'type': 'object', 'properties': {}}},
]

import datetime
JST = datetime.timezone(datetime.timedelta(hours=9))
_unames = {}
def uname(uid):
    if uid not in _unames:
        try: _unames[uid] = api('GET', f'/users/{uid}')['username']
        except Exception: _unames[uid] = uid[:6]
    return _unames[uid]

def is_card(p):
    atts = (p.get('props') or {}).get('attachments') or []
    return any(a.get('actions') is not None for a in atts)

def fmt_post(p):
    t = datetime.datetime.fromtimestamp(p['create_at'] / 1000, JST).strftime('%m-%d %H:%M')
    msg = (p.get('message') or '').strip().replace('\r', '')
    if len(msg) > 1500: msg = msg[:1500] + ' …(truncated)'
    msg = msg.replace('\n', '\n    ')
    return f"[{t} JST] {uname(p['user_id'])} (post {p['id']}): {msg}"

def visible(p):
    return not p.get('delete_at') and not p.get('type', '').startswith('system_') and not is_card(p) and not (p.get('props') or {}).get('agent_status') and (p.get('message') or '').strip()

def _limit(args, default=20, mx=100):
    try: n = int(args.get('limit') or default)
    except Exception: n = default
    return max(1, min(n, mx))

def _current_turn_channel():
    ts = active_turns()
    if len(ts) == 1: return ts[0]['channel_id']
    if not ts: raise RuntimeError('no active turn')
    chans = {t['channel_id'] for t in ts}
    if len(chans) == 1: return chans.pop()
    raise Ambiguous('multiple turns in different channels are running; pass channel id explicitly')

def read_thread(args):
    post = args.get('post_id') or 'current'
    if post in ('current', 'this', 'trigger'):
        st = state()
        if not st.get('channel_id'): raise RuntimeError('no active turn')
        post = st.get('root_id') or st['post_id']
    else:
        resolve_post(post, thread_scope=False)
    p = api('GET', f'/posts/{post}')
    root = p.get('root_id') or p['id']
    d = api('GET', f'/posts/{root}/thread')
    posts = sorted([x for x in d.get('posts', {}).values() if visible(x)], key=lambda x: (x['create_at'], x['id']))
    before = args.get('before')
    if before:
        idx = next((i for i, x in enumerate(posts) if x['id'] == before), None)
        if idx is not None: posts = posts[:idx]
    lim = _limit(args)
    shown = posts[-lim:]
    head = f"thread root {root}: {len(posts)} posts" + (f", showing last {len(shown)}" if len(shown) < len(posts) else '')
    if len(shown) < len(posts): head += f" (older posts exist: call read_thread with before={shown[0]['id']})"
    return head + '\n' + '\n'.join(fmt_post(x) for x in shown)

def read_channel(args):
    ch = args.get('channel_id') or _current_turn_channel()
    if ch not in allowed_channels(): raise RuntimeError('channel is not shared by the requesting user and the bot')
    q = f"/channels/{ch}/posts?per_page={_limit(args, 20, 100)}"
    if args.get('before'): q += f"&before={args['before']}"
    if args.get('since'):
        try:
            sv = args['since']
            ms = int(sv) if str(sv).isdigit() else int(datetime.datetime.fromisoformat(str(sv)).timestamp() * 1000)
            q += f"&since={ms}"
        except Exception: pass
    d = api('GET', q)
    posts = sorted([x for x in d.get('posts', {}).values() if visible(x)], key=lambda x: (x['create_at'], x['id']))
    head = f"channel posts: {len(posts)} shown (newest last)."
    if posts: head += f" For older posts call read_channel with before={posts[0]['id']}."
    return head + '\n' + '\n'.join(fmt_post(x) for x in posts)

def search_posts(args):
    terms = (args.get('terms') or '').strip()
    if not terms: raise RuntimeError('terms required')
    allowed = allowed_channels()
    teams = {c.get('team_id') for c in allowed.values() if c.get('team_id')}
    found = {}
    for tm in teams:
        try: d = api('POST', f'/teams/{tm}/posts/search', {'terms': terms, 'is_or_search': bool(args.get('is_or_search'))})
        except Exception: continue
        for i, p in d.get('posts', {}).items():
            if p.get('channel_id') in allowed and visible(p): found[i] = p
    posts = sorted(found.values(), key=lambda x: (x['create_at'], x['id']))[-_limit(args, 20, 50):]
    return f"search '{terms}': {len(posts)} hits (channels shared by the requesting user and the bot only)\n" + '\n'.join(fmt_post(x) for x in posts)

def get_user(args):
    name = (args.get('name') or '').strip().lstrip('@')
    if not name: raise RuntimeError('name required')
    try: u = api('GET', f'/users/username/{name}')
    except Exception: raise RuntimeError(f'user {name} not found')
    return json.dumps({'username': u.get('username'), 'nickname': u.get('nickname'), 'first_name': u.get('first_name'),
                       'last_name': u.get('last_name'), 'position': u.get('position'), 'is_bot': u.get('is_bot', False),
                       'id': u.get('id')}, ensure_ascii=False)

_post_times = []
def post_message(args):
    text = (args.get('text') or '').strip()
    if not text: raise RuntimeError('text required')
    st = state()
    if not st.get('channel_id'): raise RuntimeError('no active turn')
    now = time.time()
    _post_times[:] = [t for t in _post_times if now - t < 300]
    if len(_post_times) >= int(os.environ.get('POST_MESSAGE_MAX_PER_5MIN', '5')) or (_post_times and now - _post_times[-1] < 3):
        raise RuntimeError('rate limited: post_message may be used only for a brief acknowledgement; put the rest in your final answer')
    d = api('POST', '/posts', {'channel_id': st['channel_id'], 'root_id': st.get('root_id') or st.get('post_id') or '', 'message': text[:600],
                               'props': {'agent_ack': True}})
    _post_times.append(now)
    try:
        if MCP_ID:
            f = f'{R}/data/acks/{MCP_ID}'
            os.makedirs(os.path.dirname(f), exist_ok=True); open(f, 'w').write(str(now))
    except Exception: pass
    return f"posted to the current thread (post {d.get('id')})"

def call_tool(name, args):
    if name == 'post_message': return post_message(args)
    if name == 'read_thread': return read_thread(args)
    if name == 'read_channel': return read_channel(args)
    if name == 'search_posts': return search_posts(args)
    if name == 'get_user': return get_user(args)
    if name == 'add_reaction':
        pid = resolve_post(args.get('post')); emo = norm_emoji(args.get('emoji'))
        api('POST', '/reactions', {'user_id': bot_id(), 'post_id': pid, 'emoji_name': emo})
        return f'added :{emo}: to post {pid}'
    if name == 'remove_reaction':
        pid = resolve_post(args.get('post')); emo = norm_emoji(args.get('emoji'))
        api('DELETE', f'/users/{bot_id()}/posts/{pid}/reactions/{emo}')
        return f'removed :{emo}: from post {pid}'
    if name == 'list_custom_emoji':
        em = api('GET', '/emoji?per_page=200')
        names = [e['name'] for e in em] if isinstance(em, list) else []
        return 'custom emoji: ' + (', '.join(names) if names else '(none)') + '\nstandard examples: +1, -1, eyes, white_check_mark, heart, tada, smile, joy, pray, rocket, fire, x'
    raise RuntimeError('unknown tool ' + name)

def reply(i, result=None, error=None):
    m = {'jsonrpc': '2.0', 'id': i}
    if error is not None: m['error'] = error
    else: m['result'] = result
    sys.stdout.write(json.dumps(m) + '\n'); sys.stdout.flush()

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try: m = json.loads(line)
        except Exception: continue
        meth = m.get('method'); i = m.get('id')
        if i is None: continue   # notification
        if meth == 'initialize':
            reply(i, {'protocolVersion': m.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'mattermost-reactions', 'version': '1.0'}})
        elif meth == 'tools/list':
            reply(i, {'tools': TOOLS})
        elif meth == 'tools/call':
            p = m.get('params', {})
            try:
                txt = call_tool(p.get('name'), p.get('arguments') or {})
                reply(i, {'content': [{'type': 'text', 'text': txt}]})
            except Exception as e:
                reply(i, {'content': [{'type': 'text', 'text': 'error: ' + str(e)[:300]}], 'isError': True})
        elif meth == 'ping':
            reply(i, {})
        else:
            reply(i, error={'code': -32601, 'message': 'method not found'})

if __name__ == '__main__':
    main()
