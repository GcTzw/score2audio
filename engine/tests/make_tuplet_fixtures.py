"""Author three public synthetic 6/8 rhythm controls (no user's notes)."""
from pathlib import Path
from xml.etree import ElementTree as E

dest=Path(__file__).resolve().parents[1]/'samples'/'tuplet'
dest.mkdir(parents=True,exist_ok=True)
def put(p,n,v=None,**a):
    e=E.SubElement(p,n,a);e.text=v and str(v) or (str(v) if v==0 else None);return e
def make(name,kind):
    root=E.fromstring('<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list><part id="P1"/></score-partwise>')
    part=root.find('part')
    for i in (1,2):
        m=put(part,'measure',number=str(i))
        if i==1:m.append(E.fromstring('<attributes><divisions>48</divisions><key><fifths>0</fifths></key><time><beats>6</beats><beat-type>8</beat-type></time><staves>2</staves><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes>'))
        def note(pitch,duration,typ,staff=1,dot=False,frac=False,mark=None,normaltype=None):
            n=put(m,'note')
            if pitch:
                z=put(n,'pitch');put(z,'step',pitch[0]);put(z,'octave',pitch[1])
            else:put(n,'rest')
            put(n,'duration',duration);put(n,'voice',1 if staff==1 else 5);put(n,'type',typ)
            if dot:put(n,'dot')
            if frac:
                tm=put(n,'time-modification');put(tm,'actual-notes',3);put(tm,'normal-notes',2)
                if normaltype:put(tm,'normal-type',normaltype)
            put(n,'staff',staff)
            if mark:put(put(n,'notations'),'tuplet',type=mark,number='1')
        note('E5',72,'quarter',dot=True)
        if kind=='bad':
            note('C5',16,'eighth',frac=True,mark='start')
            for p,mark in zip(('D5','E5','G5','F5'),(None,'stop',None,None)):
                note(p,8,'16th',frac=True,mark=mark)
            note('E5',12,'16th');note(None,12,'16th')
        elif kind=='mixed':
            note('C5',16,'eighth',frac=True,mark='start',normaltype='16th')
            note('D5',8,'16th',frac=True,mark='stop',normaltype='16th')
            for p in ('E5','G5','F5','E5'):note(p,12,'16th')
        else:
            note('C5',24,'eighth')
            for p,mark in zip(('D5','E5','G5'),('start',None,'stop')):
                note(p,8,'16th',frac=True,mark=mark)
            note('F5',12,'16th');note('E5',12,'16th')
        put(put(m,'backup'),'duration',144)
        for p in ('C3','G3','A3'):note(p,24,'eighth',staff=2)
        note('F3',72,'quarter',staff=2,dot=True)
        assert all(sum(int(n.findtext('duration')) for n in m.findall('note') if int(n.findtext('staff'))==staff)==144 for staff in (1,2))
    E.indent(root)
    E.ElementTree(root).write(dest/name,encoding='utf-8',xml_declaration=True)
make('bad-equal-total.musicxml','bad')
make('good-triplets.musicxml','good')
make('good-mixed-triplets.musicxml','mixed')
