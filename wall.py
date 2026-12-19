"""Build the public reply wall. No external libraries, background listeners or client API calls."""
import datetime as dt
import json, os, re, sys
import urllib.request as http
from urllib.parse import urlencode
from urllib.error import HTTPError
from pathlib import Path

MYT = dt.timezone(dt.timedelta(hours=8))
STATE = Path('.github/wall.json')
BASE = Path('index.html')
ACCOUNT = 'JACK_WANGZR'
SEED = '2026-12-19'
# Conservative number of standard post reads, not billing records.
PER_DAY, TOTAL, PER_RUN = 16, 1000, 8
START = 'const issue = '

def load():
    html = BASE.read_text()
    before, sep, after = html.partition(START)
    if not sep:
        raise ValueError('Missing issue template')
    seed, n = json.JSONDecoder().raw_decode(after.lstrip())
    for p in seed:
        p.setdefault('day', SEED)
    if STATE.exists():
        s = json.loads(STATE.read_text())
    else:
        s = dict(day=SEED, used=10, total=10, since=max(p['id'] for p in seed),
                 checked=SEED+' 18:28', posts=seed, slots=[])
    return before+sep, after.lstrip()[n:], s

def save(s):
    STATE.parent.mkdir(exist_ok=True)
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2)+'\n')
    tmp.replace(STATE)

def reserve(s, now, event):
    day = now.strftime('%Y-%m-%d')
    if s['day'] > day:
        raise ValueError('Clock mismatch')
    if s['day'] != day:
        s.update(day=day, used=0, slots=[])
    # A late evening job can arrive after midnight. Charge the actual local day.
    if event in s['slots'] or len(s['slots']) >= 2:
        return 0
    n = min(PER_RUN, PER_DAY-s['used'], TOTAL-s['total'])
    if n < 5 + int('owner' not in s):
        return 0
    s['slots'].append(event)
    s.update(total=s['total']+n, used=s['used']+n,
             ticket=os.getenv('GITHUB_RUN_ID','local'), reserved=n)
    return n

class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def get(path, **params):
    token = os.environ['X_BEARER_TOKEN'].strip()
    if not token or re.search(r'\s', token):
        raise ValueError('Check Actions secret')
    req = http.Request('https://api.x.com/2/'+path+'?'+urlencode(params),
          headers={'Authorization': 'Bearer '+token, 'User-Agent':'SewerWall/1.0'})
    with http.build_opener(NoRedirect).open(req, timeout=16) as r:
        doc = json.loads(r.read(2000000))
    if doc.get('errors'):
        raise ValueError('Incomplete X response')
    return doc

def ident(i):
    if not isinstance(i,str) or not re.fullmatch('[1-9][0-9]{0,18}',i):
        raise ValueError('Invalid identifier')
    return i

def stats(p):
    m = p.get('public_metrics',{})
    def count(k):
        v=m.get(k)
        return v if type(v) is int and v >= 0 else None
    return dict(likes=count('like_count'), views=count('impression_count'))

def reply(row, owner):
    if row.get('author_id') != owner:
        raise ValueError('Wrong author')
    refs = row.get('referenced_tweets',[])
    parent = next((p['id'] for p in refs if p['type']=='replied_to'), None)
    target = row.get('in_reply_to_user_id')
    if (not parent or not target or target==owner or row.get('withheld')
            or any(p['type']=='retweeted' for p in refs)):
        return None
    # Only display a handle that X associates with this exact reply target.
    mentions = row.get('entities',{}).get('mentions',[])
    who = next((m['username'] for m in mentions if m.get('id')==target),None)
    if not who or not re.fullmatch(r'[A-Za-z0-9_]{1,15}',who):
        return None
    body = re.sub('^@'+re.escape(who)+r'(?=\s|$)\s*','',row['text'],flags=re.I).strip()
    if not body:
        return None
    stamp = dt.datetime.fromisoformat(row['created_at'].replace('Z','+00:00')).astimezone(MYT)
    return dict(id=ident(row['id']), parent=ident(parent), who=who, name=who,
        text=body, day=stamp.strftime('%Y-%m-%d'), time=stamp.strftime('%H:%M'), **stats(row))

def merge_metrics(post, row):
    post.update({k:v for k,v in stats(row).items() if v is not None})

def sync(s,now,fetch=get):
    cap = s['reserved']
    billed = 0
    posts = {p['id']:p for p in s['posts']}
    today = now.strftime('%Y-%m-%d')
    if 'owner' not in s:
        # Resolve the author once using one already verified public reply.
        known = ident(s['since'])
        row = fetch('tweets/'+known, **{'tweet.fields':'author_id,public_metrics'})['data']
        if row['id'] != known:
            raise ValueError('Wrong seed')
        s['owner'] = ident(row['author_id'])
        if posts[known]['day']==today:
            merge_metrics(posts[known],row)
        billed += 1
    owner = ident(s['owner'])
    q = {'max_results':cap-billed,'exclude':'retweets','since_id':ident(s['since']),
         'tweet.fields':'created_at,author_id,entities,in_reply_to_user_id,referenced_tweets,public_metrics,withheld'}
    if 'until' in s:
        q['until_id'] = ident(s['until'])
    result = fetch('users/'+owner+'/tweets', **q)
    rows = result.get('data',[])
    meta = result['meta']
    if len(rows)>q['max_results'] or len(rows)!=meta['result_count']:
        raise ValueError('Partial response')
    billed += len(rows)
    ids = [int(ident(p['id'])) for p in rows]
    if len(set(ids))!=len(ids) or any(i<=int(s['since']) or ('until' in s and i>=int(s['until'])) for i in ids):
        raise ValueError('Invalid page')
    high = max(ids+[int(s.get('high',s['since']))])
    if meta.get('next_token'):
        if not ids:
            raise ValueError('Empty continuation')
        s.update(high=str(high),until=str(min(ids)))
    else:
        s['since']=str(high)
        s.pop('high',None)
        s.pop('until',None)
    fresh = []
    for row in rows:
        p = reply(row,owner)
        if p and p['id'] not in posts:
            fresh.append(p)
    fresh.sort(key=lambda p:int(p['id']), reverse=True)
    # Refresh only today's older comments, at night, and only with spare capacity.
    if now.hour>=23 and 'until' not in s and billed < cap:
        chosen = sorted((p for p in posts.values() if p['day']==today),
                        key=lambda p:int(p['id']),reverse=True)[:cap-billed]
        if chosen:
            allowed = {ident(p['id']) for p in chosen}
            try:
                d=fetch('tweets',ids=','.join(sorted(allowed)), **{'tweet.fields':'public_metrics'})
                for row in d.get('data',[]):
                    if row['id'] in allowed:
                        merge_metrics(posts[row['id']], row)
            except Exception:
                print('::warning::Optional metric refresh skipped. No retry.')
            billed += len(chosen)
    s['posts']=sorted(fresh+list(posts.values()),key=lambda p:p['day'],reverse=True)
    s['total']-=cap-billed
    s['used']-=cap-billed
    s.pop('reserved')
    s.pop('ticket')
    s.update(checked=now.strftime('%Y-%m-%d %H:%M'), added=len(fresh))
    print('New verified replies:',len(fresh),'| more pending:', 'until' in s)

def build(a,b,s):
    day, clock = s['checked'].split()
    day=day.replace('-','.')
    a=a.replace('12 条嘴臭实录',str(len(s['posts']))+' 条嘴臭实录')
    a=a.replace('2026.12.19 · 马来西亚时间 · 点赞和浏览统计截至 18:28，均为评论数据',
        '最近同步 '+day+' '+clock+' MYT · 仅统计评论，历史数据按日冻结')
    a=a.replace('2026.12.19 <i>',day+' <i>')
    a=a.replace('<div class="grid" id="grid">','''<div class="archive"><label>日期 <select id="days"><option value="">全部日期</option></select></label><span>更新于 '''+day+' '+clock+''' MYT</span></div><div class="grid" id="grid">''')
    a=a.replace('</style>',"""
.archive{display:flex;align-items:center;justify-content:space-between;margin:0 0 16px;gap:8px;flex-wrap:wrap;font:12px monospace;color:#c3c2b7}
.archive select{background:#171714;color:#e8e6d7;border:1px solid #56564f;padding:6px}
.post h3{overflow-wrap:anywhere;white-space:pre-wrap}
.target time{white-space:nowrap}
@media(max-width:540px){.target time{font-size:10px}.archive{font-size:11px}}
</style>""",1)
    b=b.replace('function render(by="index"){', '''
const days=$("days");
for(const day of [...new Set(issue.map(p=>p.day))].sort().reverse()){
 const opt=buttonText("option","",day);opt.value=day;days.append(opt)
}
let currentSort="index";
days.onchange=()=>render(currentSort);
function render(by="index"){
 currentSort=by;''').replace('const list=issue.slice();','''const list=issue.filter(p=>!days.value||p.day===days.value);
 $("total").textContent=list.length;''')
    b=b.replace('b.time.localeCompare(a.time)','b.day.localeCompare(a.day)||b.id.localeCompare(a.id)')
    b=b.replace('b[by]-a[by]','(b[by]??-1)-(a[by]??-1)')
    b=b.replace('buttonText("time","",item.time)','buttonText("time","",item.day.slice(5)+" "+item.time)')
    b=b.replace('String(item[key])','String(item[key]??"—")').replace('label+" "+item[key]','label+" "+(item[key]??"暂无")')
    b=b.replace('String(item.likes)','String(item.likes??"—")').replace('String(item.views)','String(item.views??"—")')
    b=b.replace('VOL. 01   /   2026.12.19"','VOL. 01   /   "+item.day').replace('/     2026.12.19"','/     "+item.day')
    b=b.replace('for(const ch of item.text)', 'for(const ch of item.text.replace(/\\s+/g," "))')
    b=b.replace('lines.forEach((line,i)=>write(line,53,lines.length===1?1000:944+i*116,', '''if(lines.length>2){lines.length=2;lines[1]=Array.from(lines[1]).slice(0,-1).join("")+"…"}
 lines.forEach((line,i)=>write(line,53,lines.length===1?1000:944+i*116,''')
    body=json.dumps(s['posts'],ensure_ascii=True,separators=(',',':')).replace('<',r'\u003c').replace('>',r'\u003e').replace('&',r'\u0026')
    return a+body+b

def main(cmd):
    now=dt.datetime.now(MYT)
    a,b,s=load()
    if cmd=='build':
        out=Path('public')
        out.mkdir(exist_ok=True)
        (out/'index.html').write_text(build(a,b,s))
    elif cmd=='reserve':
        if reserve(s,now,os.environ['SLOT']):
            save(s)
            with open(os.environ['GITHUB_OUTPUT'],'a') as f:
                print('ready=yes',file=f)
        else:
            print('Skipped: duplicate, daily limit or budget reserve.')
    elif cmd=='sync':
        if s.get('ticket')!=os.environ['GITHUB_RUN_ID'] or s['day']!=now.strftime('%Y-%m-%d'):
            raise ValueError('No matching reservation')
        sync(s,now)
        save(s)
    else:
        raise ValueError('Unknown mode')

if __name__=='__main__':
    try:
        main(sys.argv[1])
    except HTTPError as e:
        sys.exit('X HTTP '+str(e.code)+'. Stopped without retries. Last snapshot kept.')
    except Exception as e:
        sys.exit(type(e).__name__+': stopped safely. Last snapshot kept.')
