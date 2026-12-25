"""Optional reference extraction for two validated MuseScore vector layouts.
Rejects unrecognized layouts rather than treating them as zero notes. Not an OMR engine.
Usage: python vector_note_counts.py input.pdf output.json (requires pdfplumber)
"""
import argparse, hashlib, itertools, json, pathlib, statistics
import pdfplumber

NOTEHEADS = frozenset(chr(x) for x in (0xE0A2, 0xE0A3, 0xE0A4))

def reference(path: pathlib.Path):
    pages = []
    with pdfplumber.open(path) as pdf:
        creator = str(pdf.metadata.get("Creator", ""))
        if creator.startswith("MuseScore Version: 3.4."):
            mode = "ms3"
        elif creator.startswith("MuseScore Studio Version: 4.3."):
            mode = "ms4"
        else:
            raise ValueError("只支援已實驗驗證的 MuseScore 3.4.x／4.3.x 向量排版；未產生對照。")
        for i, page in enumerate(pdf.pages, 1):
            # In these MuseScore layouts the first clefs align at the left of each system.
            treble = sorted(c["top"] for c in page.chars if c["text"] == "\ue050" and c["x0"] < page.width*.14)
            bass = sorted(c["top"] for c in page.chars if c["text"] == "\ue062" and c["x0"] < page.width*.14)
            heads = [c for c in page.chars if c["text"] in NOTEHEADS]
            if not heads or not treble or len(treble)!=len(bass) or any(not 15<b-g<70 for g,b in zip(treble,bass)):
                raise ValueError(f"第 {i} 頁無法確認雙譜表或可用音頭字形；未產生對照。")
            centers = [(a+b)/2 if mode=="ms3" else a+13 for a,b in zip(treble,bass)]
            xs = [[] for _ in centers]
            for h in heads:
                j = min(range(len(centers)), key=lambda j: abs(h["top"]-centers[j]))
                xs[j].append(h["x0"])
            counts=[]
            ends=[]
            for j,(g,b) in enumerate(zip(treble,bass)):
                bars=sorted({round(l["x0"], 2) for l in page.lines if l["width"]<1 and
                    (abs(l["top"]-(b-22.55))<1 and abs(l["height"]-20.4)<.3 if mode=="ms3"
                    else abs(l["top"]-(g-30.17))<.5 and l["height"]>25)})
                merged=[]
                for x in bars:
                    if merged and x-merged[-1]<6: merged[-1]=x
                    else: merged.append(x)
                if len(merged)<2 or merged[0] > page.width*.14 or merged[-1]<page.width*.85:
                    raise ValueError(f"第 {i} 頁第 {j+1} 譜行小節線無法定位；未產生對照。")
                ends.append(merged[-1])
                bins=[sum(x-.01<=h<y-.01 for h in xs[j]) for x,y in itertools.pairwise(merged)]
                if sum(bins)!=len(xs[j]):
                    raise ValueError(f"第 {i} 頁第 {j+1} 譜行有音頭無法分配；未產生對照。")
                counts.extend(bins)
            if max(abs(x-statistics.median(ends)) for x in ends)>10 or sum(counts)!=len(heads):
                raise ValueError(f"第 {i} 頁排版或音頭數未通過檢查；未產生對照。")
            pages.append(counts)
    if not pages:
        raise ValueError("沒有可用的頁面。")
    with path.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
    return {"schema":"score2audio-noteheads-v1","sourceSha256":digest,"pages":pages}

if __name__=="__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("pdf",type=pathlib.Path)
    ap.add_argument("output",type=pathlib.Path)
    args=ap.parse_args()
    try:
        result=reference(args.pdf)
        with args.output.open("x",encoding="utf-8") as f:
            json.dump(result,f,ensure_ascii=False,indent=2)
    except (ValueError,OSError) as e:
        ap.exit(2, str(e)+"\n")
    print(f"{len(result['pages'])} pages; {sum(map(len,result['pages']))} bar segments.")
