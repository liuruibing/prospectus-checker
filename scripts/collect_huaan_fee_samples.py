"""采集华安公开产品概要并提取运作费用章节，候选项仅供人工复核。"""
import argparse, csv, hashlib, json, re, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urljoin
import pymupdf

BASE='https://www.huaan.com.cn'
HEADERS={'User-Agent':'Mozilla/5.0'}
class Links(HTMLParser):
    def __init__(self): super().__init__(); self.current=None; self.items=[]
    def handle_starttag(self,tag,attrs):
        if tag=='a':
            href=dict(attrs).get('href','')
            if href.lower().endswith('.pdf'): self.current=[href,'']
    def handle_data(self,data):
        if self.current is not None: self.current[1]+=data
    def handle_endtag(self,tag):
        if tag=='a' and self.current is not None:
            href,title=self.current; title=title.strip()
            if '华安' in title and '产品资料概要' in title: self.items.append((href,title))
            self.current=None

def fetch(url):
    with urlopen(Request(url,headers=HEADERS),timeout=25) as r: return r.read()

def key(title):
    # 标题粗去重，留存原名，名称不确定时在结果中人工核对。
    s=re.sub(r'基金产品资料概要.*$', '', title).strip()
    return re.sub(r'(?:[（(](?:[ACBEYDFHIO]类?|[ACBEYDFHIO]份额)[）)]|[ACBEYDFHIO]类?|[ACBEYDFHIO]份额)$','',s,flags=re.I).strip()

def process(item,folder):
    index,(name,title,url)=item; result={'product_key':name,'title':title,'url':url,'file':'','sha256':'','status':'failed','reason':'','pages':[],'candidates':[],'section':''}
    try:
        data=fetch(url)
        if not data.startswith(b'%PDF-'): raise ValueError('响应不是 PDF')
        digest=hashlib.sha256(data).hexdigest(); path=folder/f'{index:03d}_{digest[:12]}.pdf'; path.write_bytes(data)
        result.update(file=str(path),sha256=digest)
        with pymupdf.open(stream=data,filetype='pdf') as pdf: pages=[p.get_text() for p in pdf]
        hits=[i for i,p in enumerate(pages) if re.search(r'基金运作相关费用',p)]
        if len(hits)!=1: raise ValueError(f'章节标题命中 {len(hits)} 次')
        start=hits[0]; section='\f'.join(pages[start:]).split('基金运作相关费用',1)[1]
        end=re.search(r'基金运作综合费用测算|[（(]三[）)]\s*基金运作综合|四[、.]\s*风险',section)
        if not end: raise ValueError('无法确定章节结束位置')
        section=section[:end.start()]; result['section']=section;result['pages']=list(range(start+1,start+2+section.count('\f')))
        aliases={'管理费':['管理费'], '托管费':['托管费'], '销售服务费':['销售服务费'], '审计费':['审计费','审计费用'], '信息披露费':['信息披露费','信息披露费用'], '指数使用费':['指数许可使用费','指数使用许可费','标的指数使用费','指数使用费'], '业绩报酬':['业绩报酬'], '其他费用':['其他费用'], '律师费':['律师费'], '公证费':['公证费'], '资产评估费':['资产评估费'], '仲裁费':['仲裁费'], '诉讼费':['诉讼费'], '份额持有人大会费用':['基金份额持有人大会费用'], '证券交易费用':['证券交易费用','证券交易费'], '期货交易费用':['期货交易费用'], '结算费用':['结算费用','结算费'], '银行汇划费用':['银行汇划费用','银行汇划费'], '开户费用':['开户费用','开户费'], '账户维护费用':['账户维护费用','账户维护费'], '基金上市费':['基金上市费'], '基金上市年费':['基金上市年费']}
        compact=re.sub(r'\s+', '', section)
        result['candidates']=[label for label,terms in aliases.items() if any(term in compact for term in terms)]; result['status']='needs_review' if not result['candidates'] else 'candidate'
    except Exception as e: result['reason']=f'{type(e).__name__}: {e}'
    return result

def main():
    p=argparse.ArgumentParser();p.add_argument('--target',type=int,default=100);p.add_argument('--max-pages',type=int,default=220);p.add_argument('--output',type=Path,required=True);a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True); folder=a.output/'pdf';folder.mkdir(exist_ok=True)
    found={}; errors=[]
    for page in range(1,a.max_pages+1):
        try:
            h=Links(); h.feed(fetch(f'{BASE}/list/624/{page}.shtml').decode('utf-8','replace'))
            for href,title in h.items:
                name=key(title)
                if len(name)>2 and name not in found: found[name]=(name,title,urljoin(BASE,href))
        except Exception as e: errors.append({'page':page,'error':str(e)})
        if page%25==0: print(f'列表页 {page}，不同标题候选 {len(found)}',flush=True)
        if len(found)>=a.target*3: break
    # 分散取样：按整个公告序列均匀选择，覆盖多时段与产品形态。
    items=list(found.values()); n=min(a.target,len(items)); chosen=[items[round(i*(len(items)-1)/max(n-1,1))] for i in range(n)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda x:process(x,folder),enumerate(chosen,1)))
    counts=Counter(x for r in results if r['status']=='candidate' for x in r['candidates'])
    output={'requested':a.target,'candidate_product_titles':len(found),'selected':len(results),'candidate_extracted':sum(r['status']=='candidate' for r in results),'needs_review':sum(r['status']=='needs_review' for r in results),'failed':sum(r['status']=='failed' for r in results),'candidate_counts':dict(counts),'list_errors':errors,'documents':results}
    (a.output/'results.json').write_text(json.dumps(output,ensure_ascii=False,indent=2))
    with (a.output/'samples.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=['product_key','title','url','file','sha256','status','reason','pages','candidates']);w.writeheader();w.writerows({k:v for k,v in r.items() if k!='section'} for r in results)
    print(json.dumps({k:v for k,v in output.items() if k not in ('documents','list_errors')},ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()
