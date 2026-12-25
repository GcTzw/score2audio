"""Offline review contract + randomized hidden-answer fixtures (not OMR accuracy)."""
import copy
import hashlib
import json
import pathlib
import random
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter

runner=sys.argv[1:]
if not runner: raise SystemExit('usage: review.py dotnet score2audio.dll')
runner=[str(pathlib.Path(s).resolve()) if pathlib.Path(s).exists() else s for s in runner]
fixtures=pathlib.Path(__file__).resolve().parents[1]/'samples'
rng=random.Random(31027)
tests=0
with tempfile.TemporaryDirectory() as td:
    d=pathlib.Path(td)
    pdf=fixtures/'Practice-two-pages.pdf'
    digest=hashlib.sha256(pdf.read_bytes()).hexdigest()
    task_base=ET.parse(fixtures/'Practice-two-pages.musicxml')
    base=task_base.getroot().find('part/measure')
    def make(counts,tempi):
        root=copy.deepcopy(task_base.getroot()); part=root.find('part')
        for old in list(part): part.remove(old)
        for i,count in enumerate(counts,1):
            m=ET.SubElement(part,'measure',number=str(i))
            if i==1: m.append(copy.deepcopy(base.find('attributes')))
            if i in tempi: ET.SubElement(ET.SubElement(m,'direction'),'sound',tempo=str(tempi[i]))
            for k in range(count):
                n=copy.deepcopy(base.find('note'))
                if k: n.insert(0,ET.Element('chord'))
                m.append(n)
        return root
    def run(counts, actual, tempos, written, strict=False, challenge=False, compare=None, bad_digest=False):
        global tests
        tests+=1
        reference=d/'ref.json'; xml=d/'primary.musicxml'; xml2=d/'second.musicxml'
        reference.write_text(json.dumps(dict(schema='score2audio-review-v2',sourceSha256=('0'*64 if bad_digest else digest),
            pages=[counts],tempoCandidates=[dict(ordinal=k,quarterBpm=v) for k,v in tempos.items()])))
        ET.ElementTree(make(actual,written)).write(xml)
        original=xml.read_bytes()
        task=[*runner,str(xml),'--source-pdf',str(pdf),'--reference-counts',str(reference),
              '--review-only','--out',str(d/'runs')]
        if strict: task+=['--strict']
        if compare is not None:
            ET.ElementTree(compare).write(xml2)
            task+=['--compare-score',str(xml2)]
        before=time.monotonic()
        out=subprocess.run(task,capture_output=True,text=True,timeout=12)
        report_file=pathlib.Path(out.stdout.strip())
        assert report_file.is_file(),out.stderr
        report=json.loads(report_file.read_text(encoding='utf-8'))
        assert report['status']=='reviewed' and xml.read_bytes()==original
        assert not any(report_file.parent.glob('*.mp3')) and not any(report_file.parent.glob('*.wav'))
        issues=report['qualityIssues']
        assert out.returncode==(4 if strict and issues else 0),out
        return {(p['Code'],p['Measure']) for p in issues},time.monotonic()-before
    workloads=[]; answers={}
    for ix in range(32):
        counts=[rng.randrange(4,9) for _ in range(rng.randrange(9,20))]
        k=rng.randrange(1,len(counts))
        typ=('clean','extra','merge','tempo')[ix//8]
        tempos={k:95}; written=dict(tempos); actual=counts[:]
        expected=set()
        if typ=='extra': actual[k-1]+=1; expected.add(('NOTE_HEAD_COUNT',str(k)))
        if typ=='merge':
            actual[k-1:k+1]=[sum(actual[k-1:k+1])]
            expected.update([('TOTAL_MEASURE_COUNT','-'),('MERGED_MEASURE_CANDIDATE',str(k))])
        if typ=='tempo':
            written={}
            expected.add(('TEMPO_MARK_REVIEW',str(k)))
        workloads.append((ix,counts,actual,tempos,written))
        answers[ix]=expected
    rng.shuffle(workloads)
    captured={}; seconds=[]
    for ix,counts,actual,tempos,written in workloads:
        captured[ix],t=run(counts,actual,tempos,written,strict=True)
        seconds.append(t)
    assert captured==answers,[(k,answers[k],v) for k,v in captured.items() if v!=answers[k]]
    expected={('TOTAL_MEASURE_COUNT','-')}
    assert run([7,0,7],[7,7],{},{} )[0]==expected  # Avoid guessing when zero-note bars explain shifts.
    assert run([6,6],[6,6],{1:95},{2:95})[0]=={('TEMPO_MARK_REVIEW','1')}  # matching value on wrong bar
    assert run([6],[6],{},{},bad_digest=True)[0]=={('INVALID_REFERENCE','-')}
    other=make([4,5],{})
    staff=other.find('part/measure/note/staff')
    if staff is None: staff=ET.SubElement(other.find('part/measure/note'),'staff')
    staff.text='2'
    assert run([4,5],[4,5],{},{},compare=other)[0]=={('ENGINE_NOTE_DISAGREEMENT','1')}
    assert run([4,5],[4,5],{},{},compare=make([4],{}))[0]=={('ENGINE_BAR_COUNT','-')}
    print(json.dumps(dict(passed=tests, hidden_cases=32,
        hidden_by_type={'clean':8,'extra':8,'merge':8,'tempo':8},
        flagged_clean=0,mean_cli_seconds=round(sum(seconds)/len(seconds),3))))
