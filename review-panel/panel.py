"""Generate a self-contained, read-only Score2Audio v0.3 review HTML."""
from __future__ import annotations
import argparse
import base64
from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import tempfile
from xml.etree import ElementTree as ET
import pdfplumber
import pypdfium2 as pdfium
from tempo_patch import SCHEMA, all_positions, approved_candidates, digest, explain_offset, musicxml
from PIL import Image, ImageDraw

DPI = 144
MAX_PAGES = 80
MAX_BARS = 3000
ZOOM = 2.7

@dataclass(frozen=True)
class Box:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float

def close(a, b, tol=.75):
    return abs(a-b)<=tol

def source_boxes(doc):
    """Read vector staff geometry; return no boxes on ambiguous page layouts."""
    out = []
    for page in doc.pages:
        # Engravers can draw staff lines one bar at a time, so join touching segments.
        groups={}
        for l in page.lines:
            if l['width']>=20 and l['height']<.15:
                groups.setdefault(round(l['top'],2),[]).append((l['x0'],l['x1']))
        lines=[]
        for y,spans in sorted(groups.items()):
            joined=[]
            for a,b in sorted(spans):
                if joined and a-joined[-1][1]<1:
                    joined[-1]=(joined[-1][0],max(b,joined[-1][1]))
                else:joined.append((a,b))
            lines.extend(dict(x0=a,x1=b,top=y) for a,b in joined if b-a>page.width*.35)
        if len(lines)%10 or not lines:
            raise ValueError(f'第 {page.page_number} 頁不是可確認的鋼琴雙譜表向量排版。')
        boxes=[]
        for i in range(0,len(lines),10):
            top,bottom=lines[i:i+5],lines[i+5:i+10]
            for staff in (top,bottom):
                diffs=[b['top']-a['top'] for a,b in zip(staff,staff[1:])]
                if not (2<min(diffs) and max(diffs)<10 and max(diffs)-min(diffs)<.35):
                    raise ValueError(f'第 {page.page_number} 頁譜線無法定位。')
            x0,x1,yt,yb=top[0]['x0'],top[0]['x1'],top[0]['top'],bottom[-1]['top']
            if not (16<bottom[0]['top']-top[-1]['top']<105) or not all(close(l['x0'],x0) and close(l['x1'],x1) for l in top+bottom):
                raise ValueError(f'第 {page.page_number} 頁的兩個譜表無法配對。')
            # Musicnotes often draws one full-height barline; MuseScore may split it at the lower staff.
            raw=[]
            for l in page.lines:
                if (l['width']<.9 and x0-.8<=l['x0']<=x1+.8 and close(l['top'],yt) and
                    (close(l['bottom'],yb,1.3) or close(l['bottom'],bottom[0]['top'],1.3))):
                    raw.append(l['x0'])
            if not raw or max(raw)<x1-7:
                raise ValueError(f'第 {page.page_number} 頁的小節線無法確認。')
            xs=[]
            for x in sorted([x0]+raw):
                if xs and x-xs[-1]<5: xs[-1]=x
                else: xs.append(x)
            if len(xs)>2 and xs[1]-x0<65:
                # The opening repeat barline to the right of clef/key/time is not
                # a separate measure. Require SMuFL repeat dots to its right.
                first=xs[1]
                dots=[c['x0'] for c in page.chars if c['text']=='\ue044' and yt-5<c['top']<yb+18]
                if any(0<x-first<6 for x in dots) and not any(0<first-x<8 for x in dots):
                    xs.pop(1)
            boxes.extend(Box(page.page_number-1,a,yt,b,yb) for a,b in zip(xs,xs[1:]))
        if not boxes:
            raise ValueError(f'第 {page.page_number} 頁沒有可定位的小節。')
        out.append(boxes)
    return out

def check_source_counts(doc, pages, expected):
    if list(map(len,pages))!=list(map(len,expected)):
        raise ValueError('小節線數量和對照檔不一致。')
    for page, boxes, exp in zip(doc.pages,pages,expected):
        actual=[0]*len(boxes)
        for c in page.chars:
            if not ((c['fontname'].endswith('+Doremi') and c['text'] in ('Ï','w','ú')) or
                    c['text'] in ('\ue0a2','\ue0a3','\ue0a4')):
                continue
            candidates=[(i,b) for i,b in enumerate(boxes) if b.x0-2<=c['x0']<b.x1-2]
            if not candidates: raise ValueError('音頭超出已定位的小節。')
            i,_=min(candidates,key=lambda q:abs(c['top']-(q[1].y0+q[1].y1)/2))
            actual[i]+=1
        if actual!=exp:
            raise ValueError('幾何定位所得的逐節音頭數與對照不符。')

def read_json(path, limit=2_000_000):
    if path.stat().st_size>limit:
        raise ValueError('JSON 超過校譜畫面上限。')
    return json.loads(path.read_text(encoding='utf-8-sig'))

def load_score(path):
    if path.stat().st_size>32_000_000:
        raise ValueError('MusicXML 過大。')
    root=ET.parse(path).getroot()
    ns=root.tag.split('}')[0]+'}' if root.tag.startswith('{') else ''
    parts=root.findall(ns+'part')
    if root.tag!=ns+'score-partwise' or len(parts)!=1:
        raise ValueError('並排預覽目前只支援單一鋼琴聲部（可含雙譜表）的 MusicXML。')
    bars=parts[0].findall(ns+'measure')
    if not (0<len(bars)<=MAX_BARS):
        raise ValueError('小節數超過預覽範圍，或沒有小節。')
    if any(int(m.text or '1')>2 for m in parts[0].findall('.//'+ns+'staves')):
        raise ValueError('並排預覽目前最多兩個譜表。')
    return [m.get('number','?') for m in bars]

def run_muse(exe, inp, out):
    completed=subprocess.run([exe,'-r',str(DPI),'-o',str(out),str(inp)],stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=180,check=False)
    if completed.returncode or not any(out.parent.glob(out.stem+'*'+out.suffix)):
        raise ValueError(f'MuseScore 無法產生 {out.suffix}。請確認使用可從命令列匯出的 MuseScore 4，並關閉已開啟的 MuseScore 視窗。')

def page_paths(temp, suffix):
    numbered={}
    for f in temp.glob('engraved*'+suffix):
        m=re.fullmatch(r'engraved(?:-(\d+))?'+re.escape(suffix),f.name)
        if m:numbered[int(m.group(1) or 1)-1]=f
    return numbered

def render_score(exe, xml, count, temp):
    for suffix in ('.mpos','.svg','.png'):
        run_muse(exe,xml,temp/('engraved'+suffix))
    png,svg=page_paths(temp,'.png'),page_paths(temp,'.svg')
    if not png or len(png)>MAX_PAGES or png.keys()!=svg.keys():
        raise ValueError('MuseScore 頁面匯出不一致。')
    geometries={}
    for i, path in svg.items():
        root=ET.parse(path).getroot()
        ox,oy,w,h=map(float,root.get('viewBox').split())
        if (ox,oy)!=(0,0) or w<=0 or h<=0:
            raise ValueError('無法確認 MuseScore SVG 的座標系統。')
        ys=[]
        for e in root.iter():
            if e.get('class')=='StaffLines' and e.get('points'):
                ys.append(float(e.get('points').split()[0].split(',')[1]))
        with Image.open(png[i]) as im:
            sx,sy=im.width/w,im.height/h
        if not ys or abs(sx-sy)>.001:
            raise ValueError('無法確認 MuseScore 影像與譜線對齊。')
        geometries[i]=(sx,sy,ys)
    elements=ET.parse(temp/'engraved.mpos').findall('elements/element')
    if [e.get('id') for e in elements]!=list(map(str,range(count))):
        raise ValueError('MuseScore 畫面的小節映射和 MusicXML 不一致，不能安全定位（例如多小節休止被合併）。')
    boxes=[]
    for e in elements:
        page=int(e.get('page'))
        x,y,w,h=(float(e.get(k))*100/DPI for k in ('x','y','sx','sy'))
        sx,sy,lines=geometries[page]
        if not all(math.isfinite(v) for v in (x,y,w,h)) or w<=0 or h<=0 or y<0 or min(abs(y-l) for l in lines)>1.5:
            raise ValueError('MuseScore 小節座標沒有貼合譜線；不顯示可能錯位的裁圖。')
        boxes.append(Box(page,x*sx,y*sy,(x+w)*sx,(y+h)*sy))
    return boxes,png

def data_image(im):
    im.thumbnail((1800,1300))
    stream=io.BytesIO()
    im.save(stream,format='PNG',optimize=True)
    return 'data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode('ascii')

def framed_image(im, bounds, highlight):
    x0,y0,x1,y1=[int(round(v)) for v in bounds]
    x0,y0=max(0,x0),max(0,y0)
    x1,y1=min(im.width,x1),min(im.height,y1)
    if x1<=x0 or y1<=y0:
        raise ValueError('預覽框超出影像範圍。')
    clip=im.crop((x0,y0,x1,y1)).convert('RGB')
    if highlight:
        a,b,c,d=highlight
        a,b=max(2,a-x0),max(2,b-y0)
        c,d=min(clip.width-2,c-x0),min(clip.height-2,d-y0)
        if a<c and b<d:
            ImageDraw.Draw(clip).rectangle((a,b,c,d),outline='#08776e',width=3)
    return data_image(clip)

def source_image(doc, box, page):
    p=doc[page]
    try:
        if box is None:
            with p.render(scale=1.65).to_pil() as im:
                return data_image(im.convert('RGB'))
        w,h=p.get_size()
        left=max(0,box.x0-39); right=min(w,box.x1+31)
        top=max(0,box.y0-46); bottom=min(h,box.y1+31)
        with p.render(scale=ZOOM,crop=(left,h-bottom,w-right,top)).to_pil() as im:
            local=((box.x0-left)*ZOOM,(box.y0-top-34)*ZOOM,(box.x1-left)*ZOOM,(box.y1-top+16)*ZOOM)
            return framed_image(im,(0,0,im.width,im.height),local)
    finally:
        p.close()

def stamped_image(path, box):
    with Image.open(path) as im:
        return framed_image(im,(box.x0-64,box.y0-67,box.x1+53,box.y1+56),
            (box.x0,box.y0-42,box.x1,box.y1+33))

def select_issue(issue, numbers, source):
    code=issue['Code']; label=str(issue.get('Measure','-')); detail=issue['Detail']
    page=int(issue.get('Page',0))
    src=anchor=None
    if code=='MERGED_MEASURE_CANDIDATE':
        m=re.search(r'第\s*(\d+)\s*[–-]\s*(\d+)\s*個小節.+MusicXML\s*第\s*(\d+)',detail)
        if m:
            a,b,o=map(int,m.groups())
            anchor=o
            if source and 1<=a<=b<=len(source):
                l,r=source[a-1],source[b-1]
                if l.page==r.page and close(l.y0,r.y0):
                    src=Box(l.page,l.x0,l.y0,r.x1,l.y1)
    elif code in ('TEMPO_MARK_REVIEW','NOTE_HEAD_COUNT','ENGINE_NOTE_DISAGREEMENT'):
        m=re.search(r'第\s*(\d+)\s*個小節',detail)
        ordinal=int(m.group(1)) if m else None
        if ordinal:
            aligned=source and len(source)==len(numbers)
            if code=='TEMPO_MARK_REVIEW' and source and 1<=ordinal<=len(source):
                src=source[ordinal-1]
                if aligned and '全曲' not in detail:anchor=ordinal
            elif code in ('NOTE_HEAD_COUNT','ENGINE_NOTE_DISAGREEMENT') and 1<=ordinal<=len(numbers):
                anchor=ordinal
                if aligned:src=source[ordinal-1]
        elif numbers.count(label)==1:
            anchor=numbers.index(label)+1
    elif code.startswith('OCTAVE_') and numbers.count(label)==1:
        anchor=numbers.index(label)+1
        if source and len(source)==len(numbers):src=source[anchor-1]
    if src and page>0 and src.page+1!=page:
        # Source and engraved page numbers need not be the same.
        if code not in ('OCTAVE_NO_STOP','OCTAVE_NO_START','ENGINE_NOTE_DISAGREEMENT'):
            src=None
    if anchor and not (1<=anchor<=len(numbers)):
        anchor=None
    return src,anchor,page

LABELS={
    'NOTE_HEAD_COUNT':'音符數不同', 'TEMPO_MARK_REVIEW':'速度記號待核對',
    'TOTAL_MEASURE_COUNT':'小節數不同','MERGED_MEASURE_CANDIDATE':'疑似合併小節',
    'MEASURE_COUNT':'每頁小節數不同','PAGE_COUNT':'頁數不同','PAGE_LAYOUT_MISMATCH':'換頁對不上',
    'ENGINE_NOTE_DISAGREEMENT':'兩套辨識不一致','ENGINE_BAR_COUNT':'兩套小節數不同',
    'ENGINE_BAR_NUMBERING':'兩套小節編號不同','OCTAVE_NO_STOP':'八度記號未結束',
    'OCTAVE_NO_START':'八度記號缺起點','INVALID_REFERENCE':'原譜對照無效',
}

def content(args,exe,temp):
    report=read_json(args.report)
    numbers=load_score(args.report.parent/'recognized.musicxml')
    if report.get('measureCount')!=len(numbers):
        raise ValueError('report.json 和同資料夾的 recognized.musicxml 小節數不符。')
    issues=report.get('qualityIssues')
    if not isinstance(issues,list) or len(issues)>250 or any(not isinstance(x,dict) or not isinstance(x.get('Detail'),str) for x in issues):
        raise ValueError('report.json 的疑點超出預覽範圍或格式不符。')
    original=pdfium.PdfDocument(args.pdf)
    ref=None
    try:
        if not 0<len(original)<=MAX_PAGES:
            raise ValueError('PDF 頁數超出預覽範圍。')
        source=None; geometry_status='未驗證原譜定位；只在確認位置時顯示原譜。'
        trusted=False
        if args.reference is not None:
            ref=read_json(args.reference)
            with args.pdf.open('rb') as f:
                if ref.get('sourceSha256','').lower()!=hashlib.file_digest(f,'sha256').hexdigest():
                    raise ValueError('PDF 與對照檔不符，已停止，避免裁到錯譜。')
            if ref.get('schema') not in ('score2audio-noteheads-v1','score2audio-review-v2') or not isinstance(ref.get('pages'),list):
                raise ValueError('無法使用這個原譜對照檔。')
            trusted=True
            try:
                with pdfplumber.open(args.pdf) as doc:
                    pages=source_boxes(doc)
                    check_source_counts(doc,pages,ref['pages'])
                source=[box for page in pages for box in page]
                geometry_status='原譜定位已核對 PDF 指紋、小節線和音符頭數；未校驗逐音。'
            except ValueError:
                geometry_status='原譜版型未通過小節定位檢查；若頁碼可信，只顯示整頁，不猜位置。'
        bindings=None; candidates={}; editable={}
        if source is not None and len(source)==len(numbers) and report.get('referenceCompared') and ref.get('schema')=='score2audio-review-v2':
            xml=args.report.parent/'recognized.musicxml'
            rt,ns,bars=musicxml(xml)
            candidates=approved_candidates(ref,len(bars))
            if candidates:
                editable=all_positions(bars,ns)
                bindings=dict(schema=SCHEMA,pdfSha256=digest(args.pdf),referenceSha256=digest(args.reference),musicxmlSha256=digest(xml))
        score,png=render_score(exe, args.report.parent/'recognized.musicxml',len(numbers),temp) if issues else ([],{})
        cache={}
        entries=[]
        for issue in issues:
            typ=issue['Code']; detail=issue['Detail']; left, o, expected_page=select_issue(issue,numbers,source)
            lp=left.page if left else expected_page-1
            # Page numbers for comparing OMR engines can describe the engraved, not source, page.
            can_source=left is not None or (trusted and report.get('referenceCompared') and typ in ('NOTE_HEAD_COUNT','TEMPO_MARK_REVIEW','MEASURE_COUNT','PAGE_LAYOUT_MISMATCH','MERGED_MEASURE_CANDIDATE') and 0<=lp<len(original))
            a=None; b=None
            if can_source:
                key=(lp,left)
                if key not in cache:cache[key]=source_image(original,left,lp)
                a=cache[key]
            if o is not None:
                right=score[o-1]
                if right not in cache:cache[right]=stamped_image(png[right.page],right)
                b=cache[right]
            source_note=f'原譜第 {lp+1} 頁 · {"已框選疑點" if left else "整頁，位置待確認"}' if a else '位置未確認，不顯示可能對錯的原譜裁圖'
            target_note=f'MuseScore 第 {o} 個小節（編號 {numbers[o-1]}）· 排版第 {score[o-1].page+1} 頁' if b else '辨識小節無法可靠定位'
            tempo=None
            if typ=='TEMPO_MARK_REVIEW' and a and b and o in candidates and editable.get(o):
                tempo=dict(ordinal=o,bpm=candidates[o],
                    offsets=[dict(numerator=t.numerator,denominator=t.denominator,label=explain_offset(t)) for t in sorted(editable[o])])
            entries.append(dict(tempo=tempo,label=LABELS.get(typ,typ),detail=detail,source=a,target=b,
                sourceNote=source_note,targetNote=target_note,
                navNote=f'原譜第 {lp+1} 頁 · 第 {o} 小節' if a and o else f'辨識第 {o} 小節' if o else f'原譜第 {lp+1} 頁' if a else '位置待確認'))
        return dict(title=args.pdf.stem,count=len(numbers),geometry=geometry_status,entries=entries,patchBinding=bindings)
    finally:
        original.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--pdf',type=Path,required=True)
    p.add_argument('--report',type=Path,required=True)
    p.add_argument('--reference',type=Path)
    p.add_argument('--musescore',default=os.environ.get('SCORE2AUDIO_MUSESCORE'))
    p.add_argument('--out',type=Path,required=True)
    a=p.parse_args()
    try:
        if a.out.suffix.lower()!='.html' or a.out.exists():
            raise ValueError('--out 須為尚未存在的 HTML 路徑。')
        exe=a.musescore or next((shutil.which(n) for n in ('MuseScore4','MuseScore','musescore4','musescore') if shutil.which(n)),None)
        if not exe:raise ValueError('請用 --musescore 指定 MuseScore 4 執行檔。')
        exe=str(Path(exe).resolve())
        with tempfile.TemporaryDirectory(prefix='score-review-') as work:
            data=content(a,exe,Path(work))
        here=Path(__file__).resolve().parent
        js=(here/'panel.js').read_text(encoding='utf-8')
        css=(here/'panel.css').read_text(encoding='utf-8')
        app=(here/'panel.html').read_text(encoding='utf-8')
        token=base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()
        payload=json.dumps(data,ensure_ascii=False,separators=(',',':')).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
        a.out.parent.mkdir(parents=True,exist_ok=True)
        page=app.replace('__JS_HASH__',token).replace('__STYLE__',css).replace('__JS__',js).replace('__PAYLOAD__',payload)
        with a.out.open('x',encoding='utf-8',newline='\n') as f:f.write(page)
        print(f'{len(data["entries"])} 項疑點：{a.out}')
    except (ValueError,OSError,ET.ParseError,pdfium.PdfiumError,KeyError,TypeError,subprocess.TimeoutExpired) as e:
        p.exit(2,f'未產生畫面：{e}\n')
if __name__=='__main__':
    main()
