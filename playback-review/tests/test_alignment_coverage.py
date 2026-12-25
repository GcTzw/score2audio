"""Independent abstract-feature controls, no audio or music created."""
import sys
from pathlib import Path
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from audio_compare import coverage, summarize, align

def feature(bins):
    pitch=np.eye(85)[bins]
    chroma=np.eye(12)[np.asarray(bins)%12]
    n=len(bins)
    return dict(pitch=pitch,chroma=chroma,db=np.zeros(n),flux=np.zeros(n),
                start=0.,end=(n-1)*.1,duration=n*.1,n=n)

def control():
    # Feature-bin controls only. Independent pitch and pitch-class expectations.
    a=feature([12]*100)
    b=feature([24]*100)
    xy=np.column_stack((np.arange(100),np.arange(100)))
    z=summarize(a,b,xy)
    assert z['aligned_chroma_similarity']==1 and z['aligned_pitch_energy_similarity']==0
    assert z['whole_track_similarity'] is None and z['alignment_review_required']
    assert z['alignment_coverage']['reference']['possible_register_intervals']==[
        dict(start_sec=0.,end_sec=10.,duration_sec=10.)]
    assert z['alignment_coverage']['matched_only_metrics']['reference_frames']==0
    # Only local difference (2 seconds) even while overall raw score remains high.
    x=feature([12]*40+[24]*20+[12]*40)
    z=summarize(a,x,xy)
    assert z['aligned_chroma_similarity']==1 and z['aligned_pitch_energy_similarity']==.8
    assert z['whole_track_similarity'] is None
    assert z['alignment_coverage']['reference']['possible_register_intervals']==[
        dict(start_sec=4.,end_sec=6.,duration_sec=2.)]
    assert z['alignment_coverage']['reference']['supported_active_fraction']==.8
    assert z['alignment_coverage']['matched_only_metrics']['reference_frames']==80
    # Matched same feature must not fail even with repeated DTW steps.
    z=summarize(a,a,xy)
    assert z['whole_track_similarity']['pitch_energy_similarity']==1
    # Candidate-only extra material is captured on its own axis.
    extra=feature([12]*50+[17]*20+[12]*50)
    path=np.array([(k,k) for k in range(50)]+[(49,k) for k in range(50,70)]+[(k,k+20) for k in range(50,100)])
    c=coverage(a,extra,path)
    assert c['reference']['supported_active_fraction']==1
    assert c['candidate']['supported_active_fraction']==.8333
    assert c['candidate']['unsupported_intervals']==[dict(start_sec=5.,end_sec=7.,duration_sec=2.)]
    print('PASS four independent register/coverage controls')
if __name__=='__main__': control()
