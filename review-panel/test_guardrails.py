"""Read-only CLI regressions using the bundled, self-made example."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from tempo_patch import digest

base=Path(__file__).resolve().parent
ex=base/'example'
token=json.loads((ex/'example-patch.json').read_text())
score=ex/'recognized.musicxml'
before=digest(score)
with TemporaryDirectory() as path:
    d=Path(path)
    def run(args=(),ch=None,path=score):
        p=deepcopy(token)
        if ch:ch(p)
        f=d/'case.json'
        f.write_text(json.dumps(p))
        return subprocess.run([sys.executable,str(base/'tempo_patch.py'),'--score',str(path),'--pdf',str(ex/'Demo-Source.pdf'),
            '--reference',str(ex/'reference.json'),'--patch',str(f),*args],capture_output=True,text=True,encoding='utf-8')
    assert run().returncode==0
    mutations=[
        lambda p:p.update(schema='made-up'),
        lambda p:p.update(musicxmlSha256='0'*64),
        lambda p:p.update(pdfSha256='0'*64),
        lambda p:p.update(referenceSha256='0'*64),
        lambda p:p['operations'][0].update(quarterBpm=73),
        lambda p:p['operations'][0].update(offsetNumerator=1,offsetDenominator=2),
        lambda p:p['operations'][0].update(offsetDenominator=0),
        lambda p:p['operations'].append(dict(p['operations'][0])),
        lambda p:p['operations'][0].update(deleteNote=3),
        lambda p:p['operations'][0].update(ordinal=True)
    ]
    for m in mutations:
        result=run(ch=m)
        assert result.returncode==2,result
    assert run(args=['--export']).returncode==2
    assert run(args=['--apply',str(d)]).returncode==2
    assert not (d/'recognized-tempo-reviewed.musicxml').exists()
    existing=d/'existing.musicxml'
    xml=ET.parse(score)
    ET.SubElement(xml.find('part/measure'),'sound',tempo='55')
    xml.write(existing,encoding='utf-8')
    assert run(ch=lambda p:p.update(musicxmlSha256=digest(existing)),path=existing).returncode==2
    assert digest(score)==before
print('14 guardrails: preview, bindings, invalid mutations, no overwrite, and no overriding existing tempo.')
