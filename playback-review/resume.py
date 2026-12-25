"""Watch a local MusicXML approval handoff then resume render and automated output checks."""
from pathlib import Path
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid
from xml.etree import ElementTree as ET
from midi_evidence import read_midi, summarize, source_issues
from tempo_patch import inspect as inspect_tempo_patch, apply_operations

def sha(data):return hashlib.sha256(data).hexdigest()
def fs_hash(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def write_json(path,data):
    s=path.with_name(path.name+'-tmp-'+uuid.uuid4().hex[:8])
    s.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    s.replace(path)
def get_json(path):
    if path.stat().st_size>5_000_000:raise ValueError('JSON 太大。')
    return json.loads(path.read_text(encoding='utf-8-sig'))
def validate(data):
    if not 0<len(data)<=32*1024*1024:raise ValueError('MusicXML 過大或為空。')
    r=ET.fromstring(data)
    if r.tag.rsplit('}',1)[-1]!='score-partwise':raise ValueError('等待的是可讀取的 score-partwise MusicXML。')
    return r
def ffmpeg_check(ffmpeg,path):
    proc=subprocess.run([ffmpeg,'-nostdin','-v','info','-i',str(path),'-af','volumedetect','-f','null','-'],
        stdin=subprocess.DEVNULL,capture_output=True,encoding='utf-8',errors='replace',timeout=120)
    level=re.search(r'max_volume:\s*(-?[\d.]+)\s*dB',proc.stderr)
    duration=re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)',proc.stderr)
    if proc.returncode or not level or not duration:raise ValueError('MP3 無法完整解碼或無法取得音量。')
    h,m,s=duration.groups(); seconds=int(h)*3600+int(m)*60+float(s); peak=float(level.group(1))
    if not seconds>.2 or peak<=-85:raise ValueError('MP3 太短或近乎靜音。')
    return dict(seconds=seconds,peakDb=peak,verification='decodes and has audible peak; not proof of note fidelity')

def attempt(a,data,directory,inputs):
    manifest=dict(status='checking',sourceDigest=sha(data),checks={},warning='未宣稱逐音／表情與原譜相同。')
    out=directory/'已確認快照.musicxml'
    with out.open('xb') as f:f.write(data)
    # Recheck the same PDF and reference used when the waiting session began.
    if (fs_hash(a.pdf),fs_hash(a.reference))!=inputs:raise ValueError('等候期間 PDF 或對照檔被更改，請開新工作。')
    manifest['pdfSha256'],manifest['referenceSha256']=inputs
    wd=directory/'驗證'
    command=[*a.runner,str(out),'--reference-counts',str(a.reference),'--source-pdf',str(a.pdf),
         '--strict','--format','mp3','--out',str(wd),'--musescore',a.musescore]
    r=subprocess.run(command,check=False,timeout=900)
    jobs=list(wd.glob('*/report.json'))
    if len(jobs)!=1:raise ValueError('沒找到唯一的 v0.3 檢查報告；未核准。')
    report=get_json(jobs[0]);manifest['checks']['notation']=report.get('qualityIssues',[]);manifest['internalReport']=str(jobs[0].relative_to(directory))
    if r.returncode:
        manifest['status']='needs_review' if r.returncode==4 else 'render_failed'
        manifest['exitCode']=r.returncode
        return manifest
    if report.get('status')!='converted' or not report.get('referenceCompared') or report.get('qualityIssues'):
        raise ValueError('原譜對照沒有確認完成。')
    folder=jobs[0].parent
    mp3=folder/'performance.mp3'
    if not mp3.is_file() or not (folder/'playback.musicxml').is_file():raise ValueError('未找到完整輸出。')
    # Independent decode, followed by MuseScore playback-event export bound to the playback score.
    manifest['checks']['audio']=ffmpeg_check(a.ffmpeg,mp3)
    midi=directory/'播放事件.mid'
    proc=subprocess.run([a.musescore,'-o',str(midi),str(folder/'playback.musicxml')],
        stdin=subprocess.DEVNULL,capture_output=True,timeout=180)
    if proc.returncode or not midi.exists():raise ValueError('無法取得 MIDI 播放事件。')
    evidence=summarize(read_midi(midi),a.oracle)
    manifest['checks']['midi']=evidence
    source_findings=source_issues(out,a.oracle)
    if source_findings:manifest['checks']['expressionSource']=source_findings
    if evidence['failures'] or source_findings:
        manifest.update(status='playback_mismatch')
        return manifest
    if getattr(a,'reference_audio',None):
        try:
            if fs_hash(a.reference_audio)!=a.reference_audio_hash:
                raise ValueError('參考演奏在工作期間被更改，需另開工作。')
            from audio_compare import compare
            comparison=compare(a.reference_audio,mp3,a.ffmpeg)
            if comparison['reference_sha256']!=a.reference_audio_hash:
                raise ValueError('參考演奏在工作期間被更改，需另開工作。')
            write_json(directory/'音訊比對.json',comparison)
            manifest['checks']['performanceComparison']={'status':comparison['status'],'report':'音訊比對.json',
                'referenceSha256':comparison['reference_sha256'],'candidateSha256':comparison['candidate_sha256'],
                'schema':comparison['schema'],'similarityScope':comparison['similarity_scope'],
                'alignmentReviewRequired':comparison['alignment_review_required']}
        except (ImportError,OSError,ValueError,subprocess.TimeoutExpired) as e:
            manifest['checks']['performanceComparison']={'status':'not_compared','reason':str(e)}
    # Do not publish a stale result if confirmed.musicxml was edited again during the render.
    if a.confirmed.is_symlink() or not a.confirmed.is_file() or fs_hash(a.confirmed)!=manifest['sourceDigest'] or (fs_hash(a.pdf),fs_hash(a.reference))!=inputs:
        manifest.update(status='newer_input')
        return manifest
    output=directory/'可試聽.mp3'
    with mp3.open('rb') as src, output.open('xb') as dst:shutil.copyfileobj(src,dst)
    manifest.update(status='oracle_pass' if a.oracle else 'preview_ready',audio=output.name)
    return manifest

def commit_patch(a, token, patch_path):
    root,ns,bars,changes=inspect_tempo_patch(SimpleNamespace(
        score=a.original,pdf=a.pdf,reference=a.reference,patch=patch_path))
    # Bind the exact input while constructing the explicit confirmed handoff.
    if fs_hash(patch_path)!=token:
        raise ValueError('修正單在寫入中，未套用。')
    apply_operations(ns,bars,changes)
    if ns:ET.register_namespace('',ns[:-1])
    payload=ET.tostring(root,encoding='utf-8',xml_declaration=True)
    if len(payload)>32_000_000:raise ValueError('修正後 MusicXML 大小不符。')
    with a.confirmed.open('xb') as f:f.write(payload)
    print('已套用確認過的速度修正單到新副本，開始重驗。',flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ('pdf','reference','job','score2audio','musescore','ffmpeg'):
        p.add_argument('--'+k,type=Path,required=True)
    p.add_argument('--dotnet',type=Path)
    p.add_argument('--original',type=Path,help='原始 recognized.musicxml。若指定，空白工作資料夾也接受 HTML 修正單。')
    p.add_argument('--oracle',type=Path,help='獨立標準事件表；只有測試或確有參考時才提供。')
    p.add_argument('--reference-audio',type=Path,help='選填：本機授權真人演奏音檔；僅提供比較證據，不是獨立校譜標準。')
    p.add_argument('--wait-seconds',type=int,default=1800)
    a=p.parse_args()
    locked=None
    try:
        if not 1<=a.wait_seconds<=86400:raise ValueError('等候時間須為 1–86400 秒。')
        for k in ('pdf','reference','job','score2audio','musescore','ffmpeg'):
            setattr(a,k,getattr(a,k).resolve())
        for k in ('pdf','reference','score2audio','musescore','ffmpeg'):
            if not getattr(a,k).is_file():raise ValueError(f'找不到 --{k} 指定的檔案。')
        a.ffmpeg=str(a.ffmpeg);a.musescore=str(a.musescore)
        if a.score2audio.suffix.lower()=='.dll':
            dotnet=a.dotnet or shutil.which('dotnet')
            if not dotnet:raise ValueError('指定 --dotnet。')
            a.runner=[str(Path(dotnet).resolve()),str(a.score2audio)]
        else:a.runner=[str(a.score2audio)]
        if a.original:
            a.original=a.original.resolve()
            if not a.original.is_file():raise ValueError('找不到 --original 指定的 MusicXML。')
        if a.oracle:a.oracle=get_json(a.oracle)
        if a.reference_audio:
            a.reference_audio=a.reference_audio.resolve(strict=True)
            if not a.reference_audio.is_file():raise ValueError('真人演奏參考音訊必須是本機檔案。')
            a.reference_audio_hash=fs_hash(a.reference_audio)
        inputs=(fs_hash(a.pdf),fs_hash(a.reference))
        ref=get_json(a.reference)
        if ref.get('schema') not in ('score2audio-noteheads-v1','score2audio-review-v2') or inputs[0]!=ref.get('sourceSha256','').lower():
            raise ValueError('PDF 與 v0.3 原譜對照檔不一致。')
        a.job.mkdir(parents=True,exist_ok=True)
        a.confirmed=a.job/'confirmed.musicxml'
        lock=a.job/'resume.lock'
        try:
            with lock.open('x',encoding='utf-8') as f:f.write('Score2Audio local listener active\n')
            locked=lock
        except FileExistsError:
            raise ValueError('這個工作資料夾已有等候程序。（若先前意外中止，確認沒有執行後可移除 resume.lock。）')
        print(f'等候：{a.confirmed}\n在 MuseScore 修改完，另存至這個路徑，流程就會續跑。',flush=True)
        limit=time.monotonic()+a.wait_seconds
        last=None; quiet_since=0; tried=set()
        patch_path=a.job/'score-tempo-patch.json'
        seen_patch=set(); last_patch=None; patch_since=0
        if a.original:
            if a.original==a.confirmed:raise ValueError('原始辨識檔不能是 confirmed.musicxml。')
            print(f'也可把已確認的 HTML 修正單另存到：{patch_path}',flush=True)
        while time.monotonic()<limit:
            if a.confirmed.is_symlink():raise ValueError('不接受連結，請另存為實際 MusicXML 檔。')
            if not a.confirmed.is_file():
                try:
                    if a.original and patch_path.is_file() and not patch_path.is_symlink():
                        st=patch_path.stat()
                        probe=(st.st_size,st.st_mtime_ns)
                        if probe!=last_patch:last_patch=probe;patch_since=time.monotonic()
                        elif time.monotonic()-patch_since>=.9 and st.st_size<=1_000_000:
                            token=fs_hash(patch_path)
                            if token not in seen_patch:
                                seen_patch.add(token)
                                try:commit_patch(a,token,patch_path)
                                except (OSError,ValueError,KeyError,TypeError,ET.ParseError) as e:
                                    write_json(a.job/'patch-result.json',dict(status='patch_rejected',reason=str(e),patchSha256=token))
                                    print(f'未採用修正單：{e}',flush=True)
                except (FileNotFoundError,PermissionError):pass
                time.sleep(.3);continue
            try:
                stat=a.confirmed.stat()
                if stat.st_size>32*1024*1024:raise ValueError('確認檔太大。')
                probe=(stat.st_size,stat.st_mtime_ns)
                if probe!=last:
                    last=probe;quiet_since=time.monotonic();time.sleep(.3);continue
                if time.monotonic()-quiet_since<.9:time.sleep(.25);continue
                data=a.confirmed.read_bytes()
                validate(data)
            except (FileNotFoundError,PermissionError,ET.ParseError):
                time.sleep(.3);continue
            sig=sha(data)
            if sig in tried:time.sleep(.3);continue
            tried.add(sig)
            folder=a.job/('run-'+time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
            folder.mkdir()
            try:
                record=attempt(a,data,folder,inputs)
            except (OSError,ValueError,KeyError,IndexError,subprocess.TimeoutExpired) as e:
                record=dict(status='verification_failed',sourceDigest=sig,reason=str(e))
            write_json(folder/'結果.json',record)
            write_json(a.job/'latest.json',dict(run=folder.name,**record))
            print(record['status'], str(folder/'結果.json'), flush=True)
            if record.get('audio'):return 0
            print('未發布試聽檔。可繼續修改，再覆存 confirmed.musicxml。',flush=True)
        print('已到等候時限。保留所有版本及報告。')
        return 4 if tried else 3
    except (ValueError,OSError,KeyError,TypeError) as e:
        print(str(e),file=sys.stderr);return 2
    except KeyboardInterrupt:return 130
    finally:
        if locked is not None:locked.unlink(missing_ok=True)

if __name__=='__main__':sys.exit(main())
