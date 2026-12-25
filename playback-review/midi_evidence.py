"""Read SMF timing/velocity evidence, optionally compare a hand-authored fixture oracle."""
from bisect import bisect_left
from collections import Counter
from fractions import Fraction
import struct

def read_midi(path):
    b=path.read_bytes()
    if len(b)>16_000_000 or b[:4]!=b'MThd' or len(b)<14: raise ValueError('MIDI 格式或大小不符。')
    n=int.from_bytes(b[4:8],'big')
    fmt,nt,res=struct.unpack('>HHH',b[8:14])
    if fmt not in (0,1) or not 0<nt<=128 or not 0<res<32768:raise ValueError('只支援四分音符 tick 計時的 MIDI 0/1。')
    off=8+n;notes=[];releases=[];tempos=[];pedals=[];len_off=[]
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
                if kind==128 or (kind==144 and t[i+1]==0):releases.append((tick,t[i],channel))
                if kind==176 and t[i]==64:pedals.append((tick,t[i+1],channel))
                i+=1 if kind in (192,208) else 2
            if i>len(t):raise ValueError('MIDI 事件截斷。')
        len_off.append(tick)
    if not notes: raise ValueError('MIDI 沒有可播放的音符。')
    return dict(ticksPerQuarter=res,notes=notes,releases=releases,tempos=tempos,pedals=pedals,ticks=max(len_off))

def summarize(result,expected=None):
    notes=result['notes']; q=result['ticksPerQuarter']
    tick=lambda value: Fraction(str(value))*q
    summary=dict(noteOns=len(notes),tempo=[dict(quarter=str(Fraction(t,q)),bpm=round(b,3)) for t,b in sorted(set(result['tempos']))],
        velocityRange=[min(x[2] for x in notes),max(x[2] for x in notes)],sustainMessages=len(result['pedals']),quarters=str(Fraction(result['ticks'],q)))
    if expected is None:
        summary.update(verification='playback evidence only; no independent reference oracle',failures=[])
        return summary
    schema=expected.get('schema')
    if schema not in ('score2audio-playback-oracle-v1','score2audio-playback-oracle-v2'):raise ValueError('驗收譜的格式不支援。')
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
    if schema.endswith('-v2'):
        if not all(k in expected for k in ('releaseWindows','pedalTransitions','velocityStable')):
            raise ValueError('v2 驗收需包含放鍵時間窗、踏板事件及力度比對欄位。')
        def beat(t):
            return str(Fraction(t,q))

        # MIDI releases are observable; overlapping identical pitches on the same channel
        # cannot be assigned back to separate score voices by guessing FIFO or LIFO.
        observed={}
        for t,p,c in result['releases']:
            observed.setdefault((c,p),[]).append(t)
        windows={}
        for begin,end,p,c in expected['releaseWindows']:
            if tick(begin)>tick(end):raise ValueError('放鍵時間窗起訖顛倒。')
            windows.setdefault((c,p),[]).append((tick(begin),tick(end)))
        if sum(map(len, windows.values()))!=len(expected['noteOns']):
            raise ValueError('v2 每個預期起音都要有一個放鍵時間窗。')
        for c,p in sorted(observed.keys()|windows.keys()):
            got=sorted(observed.get((c,p),[]))
            slots=sorted(windows.get((c,p),[]),key=lambda x:x[1])
            original=got.copy(); unmatched=[]
            for lo,hi in slots:
                k=bisect_left(got,lo)
                if k==len(got) or got[k]>hi:unmatched.append((lo,hi))
                else:got.pop(k)
            if unmatched or got:
                failures.append(dict(kind='duration.release',channel=c,pitch=p,observed=list(map(beat,original)),missing=[[beat(lo),beat(hi)] for lo,hi in unmatched],extra=list(map(beat,got))))
        states={}; changes=[]
        for t,v,c in sorted(result['pedals'],key=lambda row:row[0]):
            down=v>=64
            if states.get(c,False)==down:continue
            states[c]=down
            changes.append((t,int(down),c))
        tolerance=tick(expected.get('pedalToleranceQuarter',0))
        if not 0<=tolerance<=q/8:raise ValueError('踏板容差須介於零與八分之一拍。')
        gold_pedal=sorted((tick(qt),int(down),c) for qt,down,c in expected['pedalTransitions'])
        actual_pedal=sorted(changes)
        if len(gold_pedal)!=len(actual_pedal) or any(a[1:]!=b[1:] or abs(a[0]-b[0])>tolerance for a,b in zip(gold_pedal,actual_pedal)):
            failures.append(dict(kind='expression.pedal',expected=[[beat(t),d,c] for t,d,c in gold_pedal],
                observed=[[beat(t),d,c] for t,d,c in actual_pedal]))
        for p1,p2,maxgap in expected['velocityStable']:
            a=by_note.get((tick(p1[0]),p1[1]),[])
            b=by_note.get((tick(p2[0]),p2[1]),[])
            if len(a)!=1 or len(b)!=1 or abs(b[0]-a[0])>maxgap:
                failures.append(dict(kind='expression.unexpected_velocity_change',first=p1,second=p2,maxGap=maxgap))
        summary.update(verification='independent authored playback oracle (MIDI only; voice attribution and audio waveform not verified)',
            releaseEvents=len(result['releases']),pedalTransitions=[[beat(t),d,c] for t,d,c in changes],failures=failures)
        return summary
    summary.update(verification='independent authored playback oracle: pitch, onset, requested tempo and velocity relations',failures=failures)
    return summary


def source_issues(path, expected):
    """Optional source assertion for a fixture known to have no unwritten force overrides."""
    if not expected or not expected.get('forbidUnprintedDynamics'):
        return []
    import xml.etree.ElementTree as ET
    root=ET.parse(path).getroot()
    for e in root.iter():
        e.tag=e.tag.rsplit('}',1)[-1]
    failures=[]
    explicit=lambda e:e.tag=='dynamics' and e.get('print-object')!='no' and len(e)>0
    for part in root.findall('part'):
        for ordinal,m in enumerate(part.findall('measure'),1):
            for e in m:
                if e.tag=='direction' and any('dynamics' in p.attrib for p in e.findall('sound')):
                    if e.get('print-object')=='no' or not any(explicit(x) for y in e.findall('direction-type') for x in y if y.get('print-object')!='no'):
                        failures.append(dict(kind='expression.unprinted_dynamic',part=part.get('id'),bar=ordinal))
                elif (e.tag=='sound' and 'dynamics' in e.attrib) or (e.tag=='note' and 'dynamics' in e.attrib):
                    failures.append(dict(kind='expression.unprinted_dynamic',part=part.get('id'),bar=ordinal))
    return failures
