"""Independently specify intended playback for the fixture, not extracted from XML/MIDI."""
from copy import deepcopy
from pathlib import Path
import sys

from midi_evidence import read_midi, summarize, source_issues

def oracle(mode):
    # Two lines of quarter-note strikes, equal in pitch within each staff.
    notes=[[q,p] for q in range(8) for p in (48,60)]
    releases=[[f'{q*100+99}/100',q+1,p,0] for q in range(8) for p in (48,60)]
    stability=[[[0,60],[1,60],4],[[1,60],[3,60],4],[[4,60],[7,60],4]]
    gap=[[[4,60],[3,60],10]]
    if mode=='lyric-only':
        stability.append([[3,60],[4,60],4]); gap=[]
    if mode=='unison':
        notes[0]=[0,60]
        # MuseScore 4.7.8 renders simultaneous same-key attacks with a zero-tick
        # gate before the surviving strike. Expect one surviving full-length key.
        # This is an explicit renderer calibration; it does not verify two voice gates.
        releases[0]=[0,0,60,0]
        stability[0]=[[1,60],[2,60],4]
    return dict(schema='score2audio-playback-oracle-v2',noteOns=notes,releaseWindows=releases,
                pedalTransitions=[[1,1,0],[3,0,0]],pedalToleranceQuarter='1/100',
                requireTempo=[[0,100]],velocityGap=gap,velocityStable=stability,
                forbidUnprintedDynamics=True)

if __name__=='__main__':
    e=Path(sys.argv[1])
    wanted={'clean':[], 'short':['duration.release'], 'no-pedal':['expression.pedal'],
            'lyric-only':[], 'fake-ff':['expression.unexpected_velocity_change'],
            'override-only':['expression.unprinted_dynamic'], 'unison':[]}
    for k, want in wanted.items():
        ref=oracle(k)
        score=e/(k+'.musicxml')
        result=summarize(read_midi(e/(k+'.mid')),ref)
        failures=[f['kind'] for f in result['failures']+source_issues(score,ref)]
        assert failures==want,(k,failures,want)
        print(k, failures or 'PASS')
    # A real loss or early release of that surviving same key must still flag.
    same=read_midi(e/'unison.mid')
    broken=deepcopy(same)
    broken['releases'].remove((479,60,0))
    assert {x['kind'] for x in summarize(broken,oracle('unison'))['failures']}=={'duration.release'}
    broken=deepcopy(same)
    broken['notes'].remove((0,60,80,0))
    assert {x['kind'] for x in summarize(broken,oracle('unison'))['failures']}=={'pitch/onset'}
    print('unison missing release and missing hit each blocked')
