#!/usr/bin/env python3
"""One-time setup via REST API (idempotent): bot + token, team/channel membership, invite link. Prints no secrets."""
import json, urllib.request, os
R=os.path.dirname(os.path.abspath(__file__)); B='http://127.0.0.1:8065/api/v4'
def call(m,p,d=None,tok=None):
    r=urllib.request.Request(B+p,method=m,data=json.dumps(d).encode() if d is not None else None,headers={'Content-Type':'application/json',**({'Authorization':'Bearer '+tok} if tok else {})})
    try:
        x=urllib.request.urlopen(r); return json.load(x),x.headers
    except urllib.error.HTTPError as e: return {'err':e.read().decode()[:200],'code':e.code},None
admin=os.environ.get('MM_ADMIN_USER','admin')
d,h=call('POST','/users/login',{'login_id':admin,'password':os.environ.get('MM_ADMIN_PASSWORD') or open(R+'/secrets/admin.pw').read().strip()})
tok=h['Token']
botname=os.environ.get('BOT_NAME','agent')
bots,_=call('GET','/bots?per_page=100',tok=tok)
bot=next((b for b in bots if b['username']==botname),None)
if not bot: bot,_=call('POST','/bots',{'username':botname,'display_name':os.environ.get('BOT_DISPLAY_NAME',botname.capitalize()),'description':'ACP coding agent via mattermost-agent-bridge'},tok)
uid=bot['user_id']
tf=R+'/secrets/bot.token'
if not os.path.exists(tf):
    t,_=call('POST',f'/users/{uid}/tokens',{'description':'acp-bridge'},tok)
    os.makedirs(os.path.dirname(tf),exist_ok=True)
    fd=os.open(tf,os.O_WRONLY|os.O_CREAT,0o600); os.write(fd,t['token'].encode()); os.close(fd)
team,_=call('GET','/teams/name/'+os.environ.get('MM_TEAM','main'),tok=tok)
call('POST',f"/teams/{team['id']}/members",{'team_id':team['id'],'user_id':uid},tok)
for cn in ('town-square', os.environ.get('MM_CHANNEL', botname)):
    ch,_=call('GET',f"/teams/{team['id']}/channels/name/{cn}",tok=tok)
    call('POST',f"/channels/{ch['id']}/members",{'user_id':uid},tok)
open(R+'/invite-link.txt','w').write(f"{os.environ.get('MM_SITEURL', 'http://127.0.0.1:8065')}/signup_user_complete/?id={team['invite_id']}\n")
print('ok bot',uid,'team',team['id'])
