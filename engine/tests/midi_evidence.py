"""Read SMF timing/velocity evidence, optionally compare a hand-authored fixture oracle."""
from collections import Counter
from fractions import Fraction
import struct

def read_midi(path):
    b=path.read_bytes()
    if len(b)>16_000_000 or b[:4]!=b'MThd' or len(b)<14: raise ValueError('MIDI 格式或大小不符。')
    n=int.from_bytes(b[4:8],'big')
    fmt,nt,res=struct.unpack('>HHH',b[8:14])
    if fmt not in (0,1) or not 0<nt<=128 or not 0<res<32768:raise ValueError('只支援四分音符 tick 計時的 MIDI 0/1。')
    off=8+n;notes=[];tempos=[];pedals=[];len_off=[]
    for _ in range(nt):
        if b[off:off+4]!=b'MTrk':raise ValueError('MIDI 缺少軌道。')
        n=int.from_bytes(b[off+4:off+8],'big');t=b[off+8:off+8+n];off+=8+n
        if len(t)!=n:raise ValueError('MIDI 軌道截斷。')
        i=0;tick=0;status=None
        def var(i):
            value=0
            for _ in range(4):
                q=t[i];i+=1;value=(value<<7)+(q&127)
                if q<128:return value,i
            raise ValueError('MIDI 可變長度欄位錯誤。')
        while i<len(t):
            dt,i=var(i);tick+=dt
            current=t[i]
            if current>=128:status=current;i+=1
            if status is None:raise ValueError('MIDI 狀態不完整。')
            if status==255:
                k=t[i];i+=1;size,i=var(i)
                if k==81 and size==3:
                    v=int.from_bytes(t[i:i+size],'big')
                    if not v:raise ValueError('MIDI 速度不能是零。')
                    tempos.append((tick,60_000_000/v))
                i+=size
                status=None
            elif status in (240,247):
                size,i=var(i);i+=size;status=None
            elif status>=240:raise ValueError('MIDI 含未支援的事件。')
            else:
                kind=status&240; channel=status&15
                if kind==144 and t[i+1]>0:notes.append((tick,t[i],t[i+1],channel))
                if kind==176 and t[i]==64:pedals.append((tick,t[i+1],channel))
                i+=1 if kind in (192,208) else 2
            if i>len(t):raise ValueError('MIDI 事件截斷。')
        len_off.append(tick)
    if not notes: raise ValueError('MIDI 沒有可播放的音符。')
    return dict(ticksPerQuarter=res,notes=notes,tempos=tempos,pedals=pedals,ticks=max(len_off))

def summarize(result,expected=None):
    notes=result['notes']; q=result['ticksPerQuarter']
    tick=lambda value: Fraction(str(value))*q
    summary=dict(noteOns=len(notes),tempo=[dict(quarter=str(Fraction(t,q)),bpm=round(b,3)) for t,b in sorted(set(result['tempos']))],
        velocityRange=[min(x[2] for x in notes),max(x[2] for x in notes)],sustainMessages=len(result['pedals']),quarters=str(Fraction(result['ticks'],q)))
    if expected is None:
        summary.update(verification='playback evidence only; no independent reference oracle',failures=[])
        return summary
    if expected.get('schema')!='score2audio-playback-oracle-v1':raise ValueError('驗收譜的格式不支援。')
    failures=[]
    actual=Counter((t,p) for t,p,_,_ in notes)
    gold=Counter((tick(qt),p) for qt,p in expected['noteOns'])
    if gold!=actual:
        failures.append(dict(kind='pitch/onset',missing=[[str(Fraction(t,q)),p,n] for (t,p),n in (gold-actual).items()],
            extra=[[str(Fraction(t,q)),p,n] for (t,p),n in (actual-gold).items()]))
    for qt,b in expected.get('requireTempo',[]):
        if not any(t==tick(qt) and abs(v-b)<.02 for t,v in result['tempos']):
            failures.append(dict(kind='tempo',quarter=qt,bpm=b))
    by_note={}
    for t,p,v,_ in notes:by_note.setdefault((t,p),[]).append(v)
    for p1,p2,gap in expected.get('velocityGap',[]):
        a=by_note.get((tick(p1[0]),p1[1]),[])
        b=by_note.get((tick(p2[0]),p2[1]),[])
        if len(a)!=1 or len(b)!=1 or b[0]-a[0]<gap:
            failures.append(dict(kind='expression.velocity',quiet=p1,loud=p2,minGap=gap))
    summary.update(verification='independent authored playback oracle: pitch, onset, requested tempo and velocity relations',failures=failures)
    return summary
