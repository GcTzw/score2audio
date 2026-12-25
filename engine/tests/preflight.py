"""Verify real renderer outcomes and hand-authored 6/8 onsets in synthetic fixtures."""
from collections import Counter
from fractions import Fraction as F
from pathlib import Path
from midi_evidence import read_midi
import argparse,json
p=argparse.ArgumentParser()
p.add_argument('results',type=Path)
a=p.parse_args()
mat={
'bad-equal-total':None,
'good-triplets':[(0,76),('3/2',72),(2,74),('13/6',76),('7/3',79),('5/2',77),('11/4',76)],
'good-mixed-triplets':[(0,76),('3/2',72),('11/6',74),(2,76),('9/4',79),('5/2',77),('11/4',76)]
}
for name,notes in mat.items():
    (r,)=list((a.results/name).glob('*/report.json'))
    info=json.loads(r.read_text(encoding='utf-8'))
    assert (r.parent/'recognized.musicxml').is_file()
    if notes is None:
        assert info['qualityIssues']==[] and info['rhythmPreflight']=='blocked' and info['exitCode']==4
        assert [i['Code'] for i in info['rhythmAdvisories']]==['TUPLET_SCOPE_REVIEW']*2
        assert not list(r.parent.glob('*.mp3')) and not (r.parent/'musescore.stdout.log').exists()
    else:
        assert info['rhythmAdvisories']==[] and info['rhythmPreflight']=='passed'
        assert info['exitCode']==0 and (r.parent/'performance.mp3').stat().st_size>1000
        ev=read_midi(r.parent/'rhythm-check.mid')
        actual=Counter((F(t,ev['ticksPerQuarter']),p) for t,p,_,_ in ev['notes'])
        expected=Counter((F(t)+bar,p) for bar in (0,3) for t,p in notes+[(0,48),('1/2',55),(1,57),('3/2',53)])
        assert actual==expected,(name,expected-actual,actual-expected)
    print(name,info['rhythmPreflight'])
