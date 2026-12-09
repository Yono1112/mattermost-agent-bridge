#!/usr/bin/env python3
"""E2E test: as temp users, mention the bot; checks typing, reply, permission buttons (allow/reject/wrong-user), question buttons."""
import asyncio, json, sys, os, aiohttp, time
BOT=os.environ.get('BOT_NAME','agent'); R=os.path.dirname(os.path.abspath(__file__)); B='http://127.0.0.1:8065/api/v4'
class U:
    def __init__(s,name): s.name=name; s.tok=None; s.id=None
    async def login(s,ses):
        r=await ses.post(B+'/users/login',json={'login_id':s.name,'password':open(f'{R}/secrets/{s.name}.pw').read().strip()})
        s.tok=r.headers['Token']; s.id=(await r.json())['id']; s.h={'Authorization':'Bearer '+s.tok}
async def main():
    async with aiohttp.ClientSession() as ses:
        u1,u2=U('mmtest1'),U('mmtest2'); await u1.login(ses); await u2.login(ses)
        team=await (await ses.get(B+'/teams/name/'+os.environ.get('MM_TEAM','main'),headers=u1.h)).json()
        ch=await (await ses.get(B+f"/teams/{team['id']}/channels/name/{os.environ.get('MM_CHANNEL',BOT)}",headers=u1.h)).json()
        bot=(await (await ses.get(B+'/users/username/'+BOT,headers=u1.h)).json())['id']
        events=[]
        async def wsl():
            async with ses.ws_connect('ws://127.0.0.1:8065/api/v4/websocket',headers={'Origin':os.environ.get('MM_SITEURL','http://127.0.0.1:8065')}) as ws:
                await ws.send_json({'seq':1,'action':'authentication_challenge','data':{'token':u1.tok}})
                async for m in ws:
                    e=json.loads(m.data)
                    if e.get('event') in ('typing','posted','post_edited'): events.append((time.time(),e))
        asyncio.ensure_future(wsl()); await asyncio.sleep(1)
        async def say(msg,root='',user=u1):
            r=await ses.post(B+'/posts',json={'channel_id':ch['id'],'message':msg,'root_id':root},headers=user.h); return await r.json()
        async def wait_bot(root,pred,timeout=120):
            end=time.time()+timeout
            while time.time()<end:
                p=await (await ses.get(B+f'/posts/{root}/thread',headers=u1.h)).json()
                for pid in p['order']:
                    po=p['posts'][pid]
                    if po['user_id']==bot and pred(po): return po
                await asyncio.sleep(1.5)
            return None
        def card(po): return bool(po.get('props',{}).get('attachments')) and bool(po['props']['attachments'][0].get('actions'))
        async def press(po,idx,user=u1):
            a=po['props']['attachments'][0]['actions'][idx]
            r=await ses.post(B+f"/posts/{po['id']}/actions/{a['id']}",json={'cookie':a.get('cookie','')},headers=user.h)
            return r.status,(await r.text())[:300],a['name']
        if 'timeout' in sys.argv:
            print('== timeout')
            p=await say('@'+BOT+' agent-workdir内に hello_timeout.txt を作って、中身に t と書いてください。拒否・タイムアウトなら諦めて報告。')
            c=await wait_bot(p['id'],card); print('card posted')
            await asyncio.sleep(16)
            c2=await (await ses.get(B+f"/posts/{c['id']}",headers=u1.h)).json(); print('card after timeout:',c2['message'],'|',c2['props']['attachments'][0]['text'][-70:].replace('\n',' '),'| buttons left:',len(c2['props']['attachments'][0].get('actions') or []))
            r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>c['create_at']); print('REPLY:',r and r['message'][:200]); print('file exists:',os.path.exists(f'{R}/agent-workdir/hello_timeout.txt'))
            return
        print('== 1 greeting')
        p=await say('@'+BOT+' こんにちは、1+1は？'); t0=time.time()
        r=await wait_bot(p['id'],lambda x:not card(x))
        print('typing events from bot:',sum(1 for t,e in events if e['event']=='typing' and e['data'].get('user_id')==bot and t>=t0))
        print('REPLY:',r and r['message'][:300], '| root_id ok:',r and r['root_id']==p['id'])
        print('== 2 permission allow (+wrong user)')
        p=await say('@'+BOT+' agent-workdir内に hello_allow.txt を作って、中身に ok と書いてください。他のことはしないで。')
        c=await wait_bot(p['id'],card); print('card:',c and c['props']['attachments'][0]['title'], [a['name'] for a in c['props']['attachments'][0]['actions']])
        print('card text:',c['props']['attachments'][0]['text'][:200].replace('\n',' '))
        print('wrong user press ->',(await press(c,0,u2))[:2])
        print('file exists before allow:',os.path.exists(f'{R}/agent-workdir/hello_allow.txt'))
        print('requester press ->',await press(c,0,u1))
        r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>c['create_at'])
        print('REPLY:',r and r['message'][:200]); print('file exists after allow:',os.path.exists(f'{R}/agent-workdir/hello_allow.txt'))
        c2=await (await ses.get(B+f"/posts/{c['id']}",headers=u1.h)).json(); print('card updated:',c2['message'],'|',c2['props']['attachments'][0]['text'][-80:].replace('\n',' '))
        print('== 3 permission reject')
        p=await say('@'+BOT+' agent-workdir内に hello_reject.txt を作って、中身に ng と書いてください。拒否されたら諦めてそう報告して。')
        c=await wait_bot(p['id'],card); names=[a['name'] for a in c['props']['attachments'][0]['actions']]; print('buttons:',names)
        ri=[i for i,n in enumerate(names) if '拒否' in n and '以後' not in n][0]
        print('press ->',(await press(c,ri))[2])
        r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>c['create_at'])
        print('REPLY:',r and r['message'][:200]); print('file exists after reject:',os.path.exists(f'{R}/agent-workdir/hello_reject.txt'))
        print('== 4 shell command permission')
        p=await say('@'+BOT+' シェルで `date +%Y` を実行して結果だけ教えて。')
        c=await wait_bot(p['id'],card,90); print('card:',c and c['props']['attachments'][0]['text'][:160].replace('\n',' '))
        if c: print('press ->',(await press(c,0))[2])
        r=await wait_bot(p['id'],lambda x:not card(x) and (not c or x['create_at']>c['create_at'])); print('REPLY:',r and r['message'][:200])
        print('== 5 question buttons')
        p=await say('@'+BOT+' ask_user_question ツールを使って、好きな果物を「りんご」「みかん」から私に選ばせてください。答えを聞いたら一言感想を。')
        c=await wait_bot(p['id'],card); print('card:',c and [a['name'] for a in c['props']['attachments'][0]['actions']])
        print('press ->',(await press(c,0))[2])
        r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>c['create_at']); print('REPLY:',r and r['message'][:200])
        print('== 5b free-text answer')
        p=await say('@'+BOT+' ask_user_question ツールを使って、好きな動物を自由に答えさせてください（選択肢は「犬」「猫」を用意して、自由入力も許可）。答えを聞いたら復唱して。')
        c=await wait_bot(p['id'],card); names=[a['name'] for a in c['props']['attachments'][0]['actions']]; print('card:',names)
        fi=[i for i,n in enumerate(names) if '自由' in n][0]; print('press ->',(await press(c,fi))[2])
        await asyncio.sleep(4); await say('うさぎ',root=p['id'])
        r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>c['create_at'] and 'うさぎ' in x['message'] and '返信して' not in x['message']); print('REPLY:',r and r['message'][:200])
        print('== 6 thread follow-up without mention')
        p2=await say('さっきの選択肢は何だった？一言で',root=p['id'])
        r=await wait_bot(p['id'],lambda x:not card(x) and x['create_at']>p2['create_at']); print('REPLY:',r and r['message'][:200])
asyncio.run(main())
