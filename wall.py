"""Build the public reply wall. No external libraries, background listeners or client API calls."""
import datetime as dt
import json, math, os, re, sys
import urllib.request as http
from urllib.parse import urlencode
from urllib.error import HTTPError
from pathlib import Path

MYT = dt.timezone(dt.timedelta(hours=8))
STATE = Path('.github/wall.json')
BASE = Path('index.html')
ACCOUNT = 'JACK_WANGZR'
SEED = '2026-12-19'
# Milli-USD estimates. Verified Owned Read on this specific app and user timeline.
PER_DAY, TOTAL, PER_RUN = 80, 5000, 40
STANDARD = 5
OWNER_ID = '1991012123200372736'

START = 'const issue = '

# Daily selection. Prefer strong reactions, different conversations and wording.
def curate(rows):
    def score(p):
        likes, views = p['likes'] or 0, p['views'] or 0
        return (6 * math.log2(1+likes) + math.log2(1+views)
                + min(len(p['text'].strip()),16)*0.23, likes, views, int(p['id']))
    def signature(p):
        text=re.sub(r'https?://\S+', '',p['text'].casefold())
        return re.sub(r'[\W_]+','',text) or p['text']
    pool=sorted({p['id']:p for p in rows}.values(), key=score, reverse=True)
    seen, people, words, threads = set(), set(), set(), set()
    selected=[]
    for stage in range(4):
        for p in pool:
            if p['id'] in seen:
                continue
            person=p['who'].casefold()
            sig=signature(p)
            if stage<2 and person in people:
                continue
            if stage==0 and sig in words:
                continue
            if stage==2 and p['parent'] in threads:
                continue
            selected.append(p)
            seen.add(p['id'])
            people.add(person)
            words.add(sig)
            threads.add(p['parent'])
            if len(selected)==30:
                return selected
    return selected

def by_day(posts):
    days={}
    for p in posts:
        days.setdefault(p['day'],[]).append(p)
    return {date:curate(days[date]) for date in sorted(days,reverse=True)}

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
    if s.get('units') != 'milliUSD':
        s.update(used=s['used']*STANDARD,total=s['total']*STANDARD,units='milliUSD')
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
        s.update(day=day, used=0)
    slot_date=now.date()
    if event=='55 15 * * *' and now.hour<12:
        slot_date-=dt.timedelta(days=1)
    slot_day=slot_date.isoformat()
    if slot_day < s.get('slot_day',SEED):
        return 0
    if s.get('slot_day',SEED)!=slot_day:
        s.update(slots=[],slot_day=slot_day)
    # A late evening job can arrive after midnight. Charge the actual local day.
    if event in s['slots'] or len(s['slots']) >= 2:
        return 0
    n = min(PER_RUN, PER_DAY-s['used'], TOTAL-s['total'])
    if n < 5 + (STANDARD if 'owner' not in s else 0):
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
        billed += STANDARD
    owner = ident(s['owner'])
    if owner!=OWNER_ID:
        raise ValueError('Owned pricing not verified for this account')
    # Read the latest interval first. Earlier unfinished pages keep both bounds.
    pending=list(s.get('pending',[]))
    if 'until' in s:
        pending.append([s['since'],s.pop('until')])
        s['since']=s.pop('high')
    fresh=[]
    def page(lo, hi, limit):
        q = {'max_results':limit,'exclude':'retweets','since_id':ident(lo),
             'tweet.fields':'created_at,author_id,entities,in_reply_to_user_id,referenced_tweets,public_metrics,withheld'}
        if hi:
            q['until_id']=ident(hi)
        result=fetch('users/'+owner+'/tweets',**q)
        rows=result.get('data',[])
        meta=result['meta']
        if len(rows)>limit or len(rows)!=meta['result_count']:
            raise ValueError('Partial response')
        ids=[int(ident(row['id'])) for row in rows]
        if len(set(ids))!=len(ids) or any(x<=int(lo) or (hi and x>=int(hi)) for x in ids):
            raise ValueError('Invalid interval')
        if not ids and meta.get('next_token'):
            raise ValueError('Empty continuation')
        for row in rows:
            p=reply(row,owner)
            if p and p['id'] not in posts:
                fresh.append(p)
            elif p and p['day']==today:
                merge_metrics(posts[p['id']],row)
        return len(rows),str(max(ids)) if ids else lo,str(min(ids)) if meta.get('next_token') else None
    lo=s['since']
    count, high, bound=page(lo,None,cap-billed)
    billed+=count
    s['since']=high
    if bound:
        pending.append([lo,bound])
    # At most one extra call to catch up an older interval, never poll.
    if pending and cap-billed>=5:
        lo,hi=pending.pop(0)
        try:
            count,_,bound=page(lo,hi,cap-billed)
            billed+=count
            if bound:
                pending.insert(0,[lo,bound])
        except Exception:
            pending.insert(0,[lo,hi])
            billed=cap
            print('::warning::Kept the previous cursor. No retry.')
    s['pending']=pending
    fresh.sort(key=lambda p:int(p['id']),reverse=True)
    # Standard lookup costs five times as much. Reserve those units explicitly.
    if now.hour>=23 and not pending and cap-billed>=STANDARD:
        chosen=curate(p for p in posts.values() if p['day']==today)[:(cap-billed)//STANDARD]
        if chosen:
            allowed={ident(p['id']) for p in chosen}
            billed+=len(allowed)*STANDARD
            try:
                d=fetch('tweets',ids=','.join(sorted(allowed)), **{'tweet.fields':'public_metrics'})
                for row in d.get('data',[]):
                    if row['id'] in allowed:
                        merge_metrics(posts[row['id']],row)
            except Exception:
                print('::warning::Optional metric refresh skipped. No retry.')
    s['posts']=sorted(fresh+list(posts.values()),key=lambda p:p['day'],reverse=True)
    s['total']-=cap-billed
    s['used']-=cap-billed
    s.pop('reserved')
    s.pop('ticket')
    s.update(checked=now.strftime('%Y-%m-%d %H:%M'), added=len(fresh))
    print('New verified replies:',len(fresh),'| pending intervals:',len(s['pending']))

def build(a,b,s):
    daily=by_day(s['posts'])
    picks=[p for group in daily.values() for p in group]
    winners={p['id'] for p in picks}
    # Keep links to past selections working even if the day's standings change.
    archive=[p for p in s['posts'] if p['id'] not in winners and p['id'] in s.get('featured',[])]
    day, clock = s['checked'].split()
    day=day.replace('-','.')
    a=a.replace('12 条嘴臭实录','每日精选 · 最多 30 条')
    a=a.replace('X 评论精选','每日精选 30').replace('VOL. 01','DAILY')
    a=a.replace('<sup id="total">12</sup>',f'<sup id="total">{len(next(iter(daily.values()),[]))}</sup>')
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
    b=b.replace('days.onchange=()=>render(currentSort);', """
days.value=issue[0]?.day||"";
days.onchange=()=>{
 if(location.hash.startsWith("#reply-"))history.replaceState(null,"",location.pathname+location.search);
 render(currentSort)
};
function revealLinked(){
 const id=location.hash.replace(/^#reply-/,"");
 const post=issue.find(p=>p.id===id);
 if(post){days.value=post.day;render(currentSort)}
}
""")
    b=b.replace('const list=issue.filter(p=>!days.value||p.day===days.value);',
       '''const list=issue.filter(p=>(!days.value||p.day===days.value)&&!p.archived);
 const linked=issue.find(p=>p.archived&&location.hash==="#reply-"+p.id);
 if(linked&&days.value===linked.day){if(list.length>=30)list.pop();list.unshift(linked)}''')
    b=b.replace('window.addEventListener("hashchange",mark);','window.addEventListener("hashchange",()=>{if(location.hash)revealLinked();else render(currentSort);mark()});')
    b=b.replace('render();if(location.hash)requestAnimationFrame(mark);','render();if(location.hash){revealLinked();requestAnimationFrame(mark)}')
    b=b.replace('VOL. 01   /','DAILY   /')
    body=json.dumps(picks+[dict(p,archived=True) for p in archive],ensure_ascii=True,separators=(',',':')).replace('<',r'\u003c').replace('>',r'\u003e').replace('&',r'\u0026')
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
        seen=set(s.get('featured',[]))
        seen.update(p['id'] for rows in by_day(s['posts']).values() for p in rows)
        s['featured']=sorted(seen)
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
