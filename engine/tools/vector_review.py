"""Offline PDF reference extractor. Supports the previously tested MuseScore layouts and
one Musicnotes/Doremi layout. Never assumes unsupported pages contain zero measures."""
import argparse
from bisect import bisect_right
from collections import defaultdict
import hashlib
import itertools
import json
from pathlib import Path
import re
import pdfplumber
from vector_note_counts import reference as muse_reference

def reference(path):
    with pdfplumber.open(path) as doc:
        creator=str(doc.metadata.get('Creator',''))
        if creator.startswith(('MuseScore Version: 3.4.','MuseScore Studio Version: 4.3.')):
            result=muse_reference(path)
            return dict(result,schema='score2audio-review-v2',layout='MuseScore (verified vector layouts)',
                        tempoCoverage='not_supported', tempoCandidates=[])
        pages=[]; tempi=[]
        for page in doc.pages:
            coords=defaultdict(set)
            for l in page.lines:
                if l['width']<1 and abs(l['height']-69.92)<.25:
                    coords[round(l['top'],1)].add(round(l['x0'],2))
            rows=sorted(coords)
            chars=page.chars
            heads=[c for c in chars if c['fontname'].endswith('+Doremi') and c['text'] in ('Ï','w','ú')]
            if len(rows) not in (4,5) or not heads or any(y-x<80 for x,y in itertools.pairwise(rows)):
                raise ValueError(f'第 {page.page_number} 頁不符合已驗證的向量排版。掃描譜、封面及空白頁不能當對照。')
            boundaries=[]; result=[]
            for i,y in enumerate(rows):
                xs=[]
                for x in sorted(coords[y]):
                    if xs and x-xs[-1]<4: xs[-1]=x
                    else: xs.append(x)
                left,right=xs[0],xs[-1]
                if len(xs)<2 or left>page.width*.18 or right<page.width*.86:
                    raise ValueError(f'第 {page.page_number} 頁譜行邊界異常。')
                # As in the audited Doremi layout, the two piano staves share barlines.
                hs=[h for h in heads if min(range(len(rows)),key=lambda j:abs(h['top']-rows[j]-31))==i]
                bins=[sum(x-2<=h['x0']<z-2 for h in hs) for x,z in itertools.pairwise(xs)]
                if sum(bins)!=len(hs):
                    raise ValueError(f'第 {page.page_number} 頁有無法定位的音頭。')
                boundaries.append((xs, sum(map(len,pages))+len(result)))
                result.extend(bins)
            if sum(result)!=len(heads):
                raise ValueError('音頭定位不一致。')
            pages.append(result)
            for q in chars:
                if q['text']!='q' or not q['fontname'].endswith('+Doremi'):
                    continue
                valid=[(i,y) for i,y in enumerate(rows) if 8<=y-q['top']<=55]
                if len(valid)!=1:
                    continue
                candidates=sorted((c for c in chars if abs(c['top']-(q['top']-5.65))<1.5
                                   and q['x1']-1.2<=c['x0']<=q['x0']+29
                                   and c['fontname'].endswith('+TimesNewRomanPS-BoldMT')
                                   and c['text'].strip()),key=lambda c:c['x0'])
                token=''.join(c['text'] for c in candidates)
                if not re.fullmatch(r'=\d{2,3}', token):
                    continue
                bpm=int(token[1:])
                xs,base=boundaries[valid[0][0]]
                bar=bisect_right(xs,q['x0'])-1
                if 0<=bar<len(xs)-1 and 15<=bpm<=600:
                    tempi.append(dict(ordinal=base+bar+1,quarterBpm=bpm))
    if not pages:
        raise ValueError('沒有可辨識的正譜頁。')
    with path.open('rb') as f:
        digest=hashlib.file_digest(f,'sha256').hexdigest()
    return dict(schema='score2audio-review-v2',sourceSha256=digest,layout='Musicnotes Doremi (one validated layout)',
                tempoCoverage='explicit-quarter-equals-candidates-only',pages=pages,tempoCandidates=tempi)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pdf',type=Path)
    parser.add_argument('output',type=Path)
    args=parser.parse_args()
    try:
        result=reference(args.pdf)
        with args.output.open('x',encoding='utf-8') as out:
            json.dump(result,out,ensure_ascii=False,indent=2)
    except (OSError,ValueError) as e:
        parser.exit(2,str(e)+'\n')
    print(f"{sum(map(len,result['pages']))} 小節、{len(result['tempoCandidates'])} 個速度候選。")

if __name__=='__main__':
    main()
