"""Build small original scores; all pitches and times chosen by hand."""
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

def make_score(mode):
    root=ET.fromstring("""<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list><part id="P1"/></score-partwise>""")
    part=root.find('part')
    add=lambda x,s:x.append(ET.fromstring(s))
    mp='<direction placement="below"><direction-type><dynamics><mp/></dynamics></direction-type><staff>1</staff><sound dynamics="67"/></direction>'
    pedal=lambda t:f'<direction placement="below"><direction-type><pedal type="{t}" line="yes"/></direction-type><staff>2</staff></direction>'
    for bar in (1,2):
        m=ET.SubElement(part,'measure',number=str(bar))
        if bar==1:
            add(m,'<attributes><divisions>4</divisions><time><beats>4</beats><beat-type>4</beat-type></time><staves>2</staves><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes>')
            add(m,'<direction><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>100</per-minute></metronome></direction-type><sound tempo="100"/></direction>')
        if bar==2 and mode!='lyric-only':add(m,mp)
        for q in range(4):
            if bar==1 and q==1 and mode=='override-only':
                add(m,'<direction><direction-type><words print-object="no"> </words></direction-type><staff>1</staff><sound dynamics="122"/></direction>')
            if bar==1 and q==1 and mode=='fake-ff':
                add(m,'<direction placement="below"><direction-type><dynamics><ff/></dynamics></direction-type><staff>1</staff><sound dynamics="122"/></direction>')
            short=bar==1 and q==0 and mode=='short'
            lyric='<lyric number="1"><syllabic>single</syllabic><text>ff</text></lyric>' if bar==1 and q==1 else ''
            add(m,f'<note><pitch><step>C</step><octave>4</octave></pitch><duration>{2 if short else 4}</duration><voice>1</voice><type>{"eighth" if short else "quarter"}</type><staff>1</staff>{lyric}</note>')
            if short:add(m,'<note><rest/><duration>2</duration><voice>1</voice><type>eighth</type><staff>1</staff></note>')
        add(m,'<backup><duration>16</duration></backup>')
        for q in range(4):
            if bar==1 and q==1 and mode!='no-pedal':add(m,pedal('start'))
            if bar==1 and q==3 and mode!='no-pedal':add(m,pedal('stop'))
            o=4 if mode=='unison' and bar==1 and q==0 else 3
            add(m,f'<note><pitch><step>C</step><octave>{o}</octave></pitch><duration>4</duration><voice>5</voice><type>quarter</type><staff>2</staff></note>')
    return root

if __name__=='__main__':
    d=Path(sys.argv[1]); d.mkdir(parents=True,exist_ok=True)
    for case in ('clean','short','no-pedal','lyric-only','fake-ff','override-only','unison'):
        ET.ElementTree(make_score(case)).write(d/(case+'.musicxml'),encoding='utf-8',xml_declaration=True)
