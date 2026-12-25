"""Run on already-owned candidate audio, without generating or exporting sound."""
import sys, json
from pathlib import Path
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from audio_compare import decode,features,align,summarize,compare

def main():
    a=Path(sys.argv[1]);b=Path(sys.argv[2]);c=Path(sys.argv[3])
    reports={}
    reports["self_control"]=compare(a,a)
    z=reports["self_control"]
    assert z["aligned_chroma_similarity"]>.999 and z["aligned_pitch_energy_similarity"]>.999
    assert z["timing_offset_abs_p95_sec"]==0 and z["relative_dynamics_mae_db"]==0
    reports["earlier_vs_latest"]=compare(a,b)
    reports["intermediate_vs_latest"]=compare(a,c)
    assert reports["earlier_vs_latest"]["aligned_pitch_energy_similarity"]<z["aligned_pitch_energy_similarity"]
    y=decode(a,"ffmpeg")
    # Gain and leading silence are recording conditions, not musical note changes.
    aa=features(y); bb=features(np.concatenate([np.zeros(16000),y*.5]))
    z2=summarize(aa,bb,align(aa,bb))
    assert z2["aligned_chroma_similarity"]>.995
    assert abs(z2["candidate_trim_start"]-z2["reference_trim_start"]-1)<.15
    reports["gain_and_leading_silence_control"]=z2
    # Pure in-memory cropping as a known negative. No new audio file.
    cut=features(y[:int(len(y)*.85)])
    z3=summarize(aa,cut,align(aa,cut))
    assert z3["candidate_duration_sec"]<z3["reference_duration_sec"]*.9
    assert z3["timing_offset_abs_p95_sec"]>2 and z3["alignment_review_required"]
    reports["cropped_control"]=z3
    out=Path("reports/baseline-validation.json")
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps({"reference":"Existing latest exported MP3, not human recording", "results":reports},ensure_ascii=False,indent=2,allow_nan=False))
    for k,v in reports.items():
        print(k, {x:v[x] for x in ["aligned_chroma_similarity","aligned_pitch_energy_similarity","relative_dynamics_mae_db","timing_offset_abs_p95_sec"]},flush=True)
if __name__=="__main__":main()
