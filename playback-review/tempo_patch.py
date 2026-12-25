"""Apply a user-approved tempo patch to a new MusicXML, recheck, optionally export audio."""
import argparse
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET

SCHEMA='score2audio-tempo-patch-v1'

def digest(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()

def json_file(path, limit=1_000_000):
    if path.stat().st_size>limit:raise ValueError('JSON 檔太大。')
    data=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data,dict):raise ValueError('預期 JSON 物件。')
    return data

def musicxml(path):
    if not 0<path.stat().st_size<=32_000_000:raise ValueError('MusicXML 大小超過處理範圍。')
    root=ET.parse(path).getroot()
    ns=root.tag.split('}')[0]+'}' if root.tag.startswith('{') else ''
    parts=root.findall(ns+'part')
    if root.tag!=ns+'score-partwise' or len(parts)!=1:
        raise ValueError('只支援單一鋼琴聲部的 score-partwise MusicXML。')
    if any(int(v.text or '1')>2 for v in parts[0].findall('.//'+ns+'staves')):
        raise ValueError('只支援一至兩個鋼琴譜表。')
    measures=parts[0].findall(ns+'measure')
    if not 0<len(measures)<=3000:raise ValueError('MusicXML 小節數超過處理範圍。')
    return root, ns, measures

def has_tempo(bar,ns):
    return bool(bar.findall('.//'+ns+'metronome') or any('tempo' in s.attrib for s in bar.findall('.//'+ns+'sound')))

def positions(bar,ns,inherited):
    """Stable insertion anchors in the forward-moving first XML voice only."""
    d=inherited; t=Fraction(0); begun=False; candidates={}
    for i,e in enumerate(bar):
        kind=e.tag.removeprefix(ns)
        if kind=='attributes' and e.find(ns+'divisions') is not None:
            if begun:return {}
            d=int(e.findtext(ns+'divisions'))
            if not 0<d<=16384:return {}
        elif kind=='backup':break
        elif kind in ('note','forward'):
            if not begun:candidates[Fraction(0)]=i
            begun=True
            if kind=='note' and (e.find(ns+'chord') is not None or e.find(ns+'grace') is not None):
                continue
            dur=int(e.findtext(ns+'duration','0'))
            if dur<0 or d<=0:return {}
            if kind=='note' and e.find(ns+'pitch') is not None and e.findtext(ns+'staff','1')=='1' and t<=32:
                candidates.setdefault(t,i)
            t+=Fraction(dur,d)
    return candidates

def all_positions(measures,ns):
    div=1; result={}
    for i,m in enumerate(measures,1):
        if not has_tempo(m,ns):
            result[i]=positions(m,ns,div)
        for d in m.findall(ns+'attributes/'+ns+'divisions'):
            div=int(d.text)
    return result

def approved_candidates(reference, n):
    if reference.get('schema')!='score2audio-review-v2':
        raise ValueError('速度修正需要 v0.3 的向量速度對照資料。')
    pages=reference.get('pages',[])
    if not isinstance(pages,list) or any(not isinstance(p,list) or any(type(v) is not int or v<0 for v in p) for p in pages) or sum(map(len,pages))!=n:
        raise ValueError('原譜與辨識譜小節數不一致；不能靠序號套用。')
    tempi=reference.get('tempoCandidates',[])
    result={}
    for t in tempi:
        i,b=t.get('ordinal'),t.get('quarterBpm')
        if type(i) is not int or type(b) is not int or not 1<=i<=n or not 15<=b<=300:
            continue
        if i in result:
            result[i]=None  # even if equivalent, do not guess among multiple anchors.
        else:result[i]=b
    return {i:b for i,b in result.items() if b is not None}

def explain_offset(t):
    if not t:return '小節開頭'
    offset=str(t)
    return f'距小節開頭 {offset} 個四分音符'

def inspect(args):
    ref=json_file(args.reference); patch=json_file(args.patch)
    if patch.get('schema')!=SCHEMA:raise ValueError('修正單格式不支援。')
    if patch.get('musicxmlSha256')!=digest(args.score):raise ValueError('這張修正單不是給這一版 MusicXML。')
    if patch.get('pdfSha256')!=digest(args.pdf) or patch.get('pdfSha256')!=ref.get('sourceSha256','').lower():
        raise ValueError('修正單、PDF 與對照檔不符。')
    if patch.get('referenceSha256')!=digest(args.reference):
        raise ValueError('修正單使用的向量對照檔已變更。')
    root,ns,bars=musicxml(args.score)
    approved=approved_candidates(ref,len(bars))
    positions_by_bar=all_positions(bars,ns)
    ops=patch.get('operations')
    if not isinstance(ops,list) or not 0<len(ops)<=64:raise ValueError('修正單須含 1–64 個實際變更。')
    seen=set(); work=[]
    for op in ops:
        if not isinstance(op,dict) or set(op)!= {'ordinal','quarterBpm','offsetNumerator','offsetDenominator'}:raise ValueError('不支援這個修正項目。')
        i,bpm,num,den=[op[k] for k in ('ordinal','quarterBpm','offsetNumerator','offsetDenominator')]
        if any(type(v) is not int for v in (i,bpm,num,den)) or i in seen or not 0<=num<=524288 or not 1<=den<=16384 or not 1<=i<=len(bars):
            raise ValueError('小節、速度或起拍值無效，或同一小節被重複指定。')
        t=Fraction(num,den)
        if approved.get(i)!=bpm or has_tempo(bars[i-1],ns):
            raise ValueError(f'第 {i} 小節已有速度記號，或速度值沒有原譜對照依據。')
        anchor=positions_by_bar.get(i,{}).get(t)
        if anchor is None:raise ValueError(f'第 {i} 小節的拍點不是安全的插入位置。')
        seen.add(i);work.append((i,bpm,t,anchor))
    work.sort()
    return root,ns,bars,work

def run_check(a, args, base):
    runner=a.score2audio
    prefix=[str(runner.resolve())]
    if runner.suffix.lower()=='.dll':
        runtime=a.dotnet or shutil.which('dotnet')
        if not runtime:raise ValueError('Linux DLL 路徑需要指定 --dotnet。')
        prefix.insert(0,str(Path(runtime).resolve()))
    report_dir=base/'檢查'
    conversion=prefix+[str(args), '--reference-counts', str(a.reference.resolve()), '--source-pdf',str(a.pdf.resolve()),'--strict','--out',str(report_dir)]
    if not a.export:conversion+=['--review-only']
    if a.musescore:conversion+=['--musescore',str(Path(a.musescore).resolve())]
    proc=subprocess.run(conversion,check=False,timeout=900)
    reports=list(report_dir.glob('*/report.json'))
    if len(reports)!=1:
        print('未取得唯一檢查報告：未確認匯出。',file=sys.stderr)
        return 6
    report=json_file(reports[0])
    receipt={'reviewReport':str(reports[0].relative_to(base)), 'remainingIssues':report.get('qualityIssues',[]),
             'audio':str((reports[0].parent/report['audio']).relative_to(base)) if report.get('audio') else None,
             'status':report.get('status'), 'exitCode':proc.returncode}
    (base/'檢查結果.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
    if proc.returncode==4: print('有疑點仍待確認，保留修正版，不輸出音檔。')
    return proc.returncode

def apply_operations(ns,bars,changes):
    for i,bpm,t,where in changes:
        d=ET.Element(ns+'direction',{'placement':'above'})
        typ=ET.SubElement(d,ns+'direction-type')
        mark=ET.SubElement(typ,ns+'metronome')
        ET.SubElement(mark,ns+'beat-unit').text='quarter'
        ET.SubElement(mark,ns+'per-minute').text=str(bpm)
        ET.SubElement(d,ns+'sound',{'tempo':str(bpm)})
        bars[i-1].insert(where,d)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('score','pdf','reference','patch'):p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--apply',type=Path,help='明確同意另存，須指定全新資料夾；省略就只預覽。')
    p.add_argument('--score2audio',type=Path,help='v0.3 Windows exe 或 Linux DLL；套用時必填，用以重驗。')
    p.add_argument('--dotnet')
    p.add_argument('--musescore')
    p.add_argument('--export',action='store_true',help='重驗通過才匯出。')
    a=p.parse_args()
    try:
        if a.export and not a.apply:raise ValueError('--export 必須搭配 --apply。')
        if a.apply and (not a.score2audio or not a.score2audio.is_file() or a.apply.exists()):
            raise ValueError('指定有效的 --score2audio 與尚不存在的 --apply 資料夾。')
        root,ns,bars,changes=inspect(a)
        for i,bpm,t,_ in changes:
            print(f'第 {i} 小節（樂譜編號 {bars[i-1].get("number","?")}）：{explain_offset(t)}，新增 ♩＝{bpm}',flush=True)
        if not a.apply:
            print('只預覽，未修改或新增檔案。')
            return 0
        apply_operations(ns,bars,changes)
        a.apply.mkdir(parents=True)
        out=(a.apply/(a.score.stem+'-tempo-reviewed.musicxml')).resolve()
        if ns:ET.register_namespace('',ns[:-1])
        with out.open('xb') as f:ET.ElementTree(root).write(f,encoding='utf-8',xml_declaration=True)
        shutil.copyfile(a.patch,a.apply/'已確認修正.json')
        print(f'已另存：{out}',flush=True)
        return run_check(a,out,a.apply.resolve())
    except (ValueError,OSError,KeyError,TypeError,ET.ParseError,subprocess.TimeoutExpired) as e:
        p.exit(2,f'無法完成：{e}\n')
if __name__=='__main__':sys.exit(main())
