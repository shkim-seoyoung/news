"""Best-effort Naver most-read newsroom ranking collector.

Naver ranking is per publisher, NOT a site-wide popularity order.
Only publicly available titles/snippets are summarized; no fabricated text.
"""
import datetime, hashlib, json, os, re
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from collect import publication_time, article_fingerprint, KOREAN_OUTPUT_RULE, localize_articles
from event_store import same_event
from concurrent.futures import ThreadPoolExecutor

ROOT=Path(__file__).resolve().parent
KST=ZoneInfo('Asia/Seoul')
NOW=datetime.datetime.now(KST)
DATE=NOW.strftime('%Y-%m-%d')
URL='https://news.naver.com/main/ranking/popularDay.naver'
HEADERS={'User-Agent':'Mozilla/5.0 (compatible; NewsBriefing/1.0)'}

def clean(s): return re.sub(r'\s+',' ',s or '').strip()
def collect():
    r=requests.get(URL,headers=HEADERS,timeout=25);r.raise_for_status()
    soup=BeautifulSoup(r.text,'html.parser')
    found=[];seen=set()
    for block in soup.select('.rankingnews_box'):
        publisher=clean((block.select_one('.rankingnews_name') or block.select_one('strong')) .get_text(' ',strip=True)) if block.select_one('.rankingnews_name, strong') else '네이버 뉴스'
        for link in block.select('a[href]'):
            href=urljoin(URL,link.get('href',''))
            if not re.search(r'/(article|mnews/article)/\d+/\d+',href): continue
            title=clean(link.get_text(' ',strip=True))
            if len(title)<12 or re.search(r'프로농구|농구단|KBL|프로야구|연예계|열애설|팬미팅|화보|시승기|충격 반전|포토뉴스',title,re.I):continue
            if urlparse(href).hostname not in ('n.news.naver.com','news.naver.com'):continue
            canonical=urlparse(href)._replace(query='',fragment='').geturl()
            if canonical in seen:continue
            seen.add(canonical)
            found.append({'id':hashlib.sha1(canonical.encode()).hexdigest()[:14], 'title':title,'url':canonical,'source':publisher,'collected_at':NOW.isoformat(),'summary':'','category':'일반','ranking_source':'네이버 언론사별 많이 본 뉴스'})
    return found

def select_and_summarize(candidates):
    key=os.getenv('GEMINI_API_KEY','').strip()
    if not key:return []  # Do not publish unverified AI summaries
    endpoint='https://generativelanguage.googleapis.com/v1beta/models/'+os.getenv('GEMINI_MODEL','gemini-3.1-flash-lite')+':generateContent'
    prompt=(KOREAN_OUTPUT_RULE+'너는 한국 뉴스 편집자다. 제공한 네이버 언론사별 인기 기사 제목만을 근거로 주요 사회 이슈를 골라라. '
        '스포츠·연예·가십·단순 범죄·광고·선정적 기사 제외. 정책 변화, 경제 지표, 국제 사건, 안전·재난 등 공공성이 있는 소식만 선정. 건수를 채우지 마라. 정치 경제 사회 국제 문화 생활의 다양성을 고려해 최대 10건 선정. '
        '동일 사건·재탕 보도 중복 제외. 기사 본문이 없으므로 제목에서 확인되는 사실만 한 문장으로 요약하고 '
        '제목만으로 판단할 수 없는 세부 내용은 지어내지 말 것. 선정된 기사 id, category(정치/경제/사회/국제/생활·문화/기타), '
        'summary를 배열 articles로 반환. JSON만 출력. 입력: '+json.dumps(candidates[:130],ensure_ascii=False))
    response=requests.post(endpoint,headers={'x-goog-api-key':key,'Content-Type':'application/json'},json={'contents':[{'parts':[{'text':prompt}]}], 'generationConfig':{'responseMimeType':'application/json','temperature':0.1}},timeout=110)
    response.raise_for_status()
    data=json.loads(response.json()['candidates'][0]['content']['parts'][0]['text'])
    lookup={a['id']:a for a in candidates}
    out=[];used=set()
    for item in data.get('articles',[]):
        a=lookup.get(item.get('id'))
        if not a or a['id'] in used or len(out)>=10:continue
        summary=clean(item.get('summary',''))
        if not summary:continue
        used.add(a['id']);out.append({**a,'category':item.get('category','기타'),'summary':summary,'summary_basis':'제목 기반 AI 요약 · 본문 미검증'})
    return out


def extract_article_image(url):
    """Best-effort OG/Twitter article image; never use a guessed stock photo."""
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse
        p=urlparse(url)
        if p.scheme not in ('http','https') or not p.hostname:return ''
        r=requests.get(url,headers={'User-Agent':'Mozilla/5.0'},timeout=5,stream=True)
        if r.status_code!=200 or 'html' not in r.headers.get('Content-Type','').lower():return ''
        raw=b''
        for chunk in r.iter_content(8192):
            raw+=chunk
            if len(raw)>140000:break
        r.close()
        soup=BeautifulSoup(raw,'html.parser')
        for selector in ('meta[property="og:image"]','meta[name="twitter:image"]','meta[property="og:image:url"]'):
            tag=soup.select_one(selector)
            if tag and tag.get('content'):
                image=urljoin(url,tag['content'].strip())
                if urlparse(image).scheme=='https':return image
    except Exception:pass
    return ''

def dated(a):
    try:
        r=requests.get(a['url'],headers=HEADERS,timeout=7)
        r.raise_for_status()
        dt=publication_time(BeautifulSoup(r.content[:600000],'html.parser'))
        if dt and NOW-datetime.timedelta(hours=48)<=dt<=NOW:
            return dict(a,published=dt.isoformat(),date_status='date_verified')
    except Exception as exc:
        print('Naver publication check:',type(exc).__name__)
    return None

def compact_general(rows):
    out=[]
    for a in rows:
        def tokens(t):
            t=t.replace('李','李').replace('고공시위','고공 시위').replace('고공 농성','고공 시위')
            return set(re.findall(r'[가-힣]{2,}|[0-9]+[.][0-9]+%',t))
        def duplicate(b):
            x,y=tokens(a['title']),tokens(b['title'])
            shared=x&y
            if any('%' in k for k in shared) and len(shared)>=2:return True
            if any(k.endswith(('대교','터널','교차로','경찰서')) for k in shared) and len(shared)>=2:return True
            return len(shared)>=4 and len(shared)/min(len(x),len(y))>=0.65
        if not any(duplicate(b) for b in out):out.append(a)
    return out

def main():
    target=ROOT/'data'/'popular';target.mkdir(exist_ok=True)
    path=target/(DATE+'.json')
    try:
        candidates=collect()
        if not candidates:raise ValueError('Ranking article links not found; page layout or access may have changed')
        base=ROOT/'data'/(DATE+'.json')
        seen=json.loads(base.read_text(encoding='utf-8'))['articles'] if base.exists() else []
        for offset in (1,2):
            prev=target/((NOW-datetime.timedelta(days=offset)).date().isoformat()+'.json')
            if prev.exists():seen+=json.loads(prev.read_text(encoding='utf-8')).get('articles',[])
        articles=json.loads(path.read_text(encoding='utf-8')).get('articles',[]) if path.exists() else []
        articles=[a for a in articles if a.get('date_status')=='date_verified']
        selected=select_and_summarize(candidates)
        if not selected:return
        with ThreadPoolExecutor(max_workers=4) as pool:
            for a in pool.map(dated,selected):
                if not a or any(a['url']==b.get('url') or article_fingerprint(a)==article_fingerprint(b) or same_event(a,b) for b in seen+articles):continue
                articles.append(a)
        if not articles:raise ValueError('AI summary unavailable; preserving prior saved data')
        articles=compact_general(articles)
        localize_articles(articles)
        for a in articles:
            if not a.get('image_url') and a.get('url'):
                a['image_url']=extract_article_image(a['url'])
        for a in articles:
            a.setdefault('importance','보통')
        path.write_text(json.dumps({'date':DATE,'updated_at':NOW.isoformat(),'source_url':URL,'articles':articles,'note':'네이버 언론사별 인기 기사 참고 후 AI 재선정. 전체 통합 인기 순위가 아님. 제목 기반 요약.'},ensure_ascii=False,indent=2),encoding='utf-8')
        print('Saved Naver popular:',len(articles))
    except Exception as exc:
        print('Naver popular collection skipped:',str(exc)[:300])
        # Existing data is never overwritten with an empty result.

if __name__=='__main__':main()
