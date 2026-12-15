import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from mediaharvester.config import executable
from mediaharvester.files import sha256
from mediaharvester.media import FFmpegManager, mp4_name
from mediaharvester.models import State
from test_core import wait_for
from test_task_lifecycle import setup_manager


@pytest.fixture
def clips(tmp_path):
    ffmpeg=executable('ffmpeg')
    if not ffmpeg or not executable('ffprobe'):
        pytest.skip('Optional FFmpeg and FFprobe not installed')
    def generate(ext,video='libx264',audio='aac'):
        source=tmp_path/('fixture.'+ext)
        subprocess.run([ffmpeg,'-nostdin','-y','-v','error',
                        '-f','lavfi','-i','color=c=blue:s=160x90:d=0.3',
                        '-f','lavfi','-i','sine=duration=0.3',
                        '-c:v',video,'-c:a',audio,'-shortest',str(source)],check=True)
        return source
    return generate


def route_clip(monkeypatch,engine,fixture):
    def download(*args,**kwargs):
        if engine=='yt-dlp':
            target=Path(args[0]['temp'])/('media'+fixture.suffix)
            shutil.copyfile(fixture,target)
            return {'files':[str(target)]}
        target=args[2]/('aria-payload' if engine=='aria2' else 'payload.part')
        shutil.copyfile(fixture,target)
        return target
    monkeypatch.setattr('mediaharvester.download.executable',
                        lambda name: ('aria2c' if engine=='aria2' else None) if name=='aria2c' else executable(name))
    if engine=='yt-dlp':
        monkeypatch.setattr('mediaharvester.download.run_job',download)
    elif engine=='aria2':
        monkeypatch.setattr('mediaharvester.aria2.Aria2Backend.download',download)
    else:
        monkeypatch.setattr('mediaharvester.download.HttpBackend.download',download)


def enqueue(manager,engine,ext,title='Release 1.2'):
    media=dict(url='https://example.com/video',title=title,kind='video',ext=ext,identity='id')
    selector=''
    if engine=='yt-dlp':
        media['formats']=[dict(format_id='v',ext=ext),dict(format_id='a',ext=ext)]
        selector='v+a'
    return manager.add(media,selector=selector)


@pytest.mark.parametrize('engine,actual,declared',[
    ('httpx','webm','webm'),('aria2','mov','mp4'),('yt-dlp','mkv','mkv'),
    ('aria2','mp4','mp4'),('httpx','mp4','mov'),
])
def test_queue_publishes_real_mp4_with_audio(tmp_path,monkeypatch,clips,engine,actual,declared):
    fixture=clips(actual,*(['libvpx-vp9','libopus'] if actual=='webm' else []))
    route_clip(monkeypatch,engine,fixture)
    repo,manager=setup_manager(tmp_path)
    try:
        task=enqueue(manager,engine,declared)
        wait_for(lambda:task.state in (State.COMPLETED,State.FAILED))
        assert task.state==State.COMPLETED,task.error
        path=Path(task.final)
        assert path.name=='Release 1.2.mp4'
        ff=FFmpegManager()
        assert ff.video_conversion(path,'.mp4',threading.Event()) is None
        assert {s['codec_name'] for s in ff.probe(path,threading.Event())['streams']}=={'h264','aac'}
        assert task.digest==sha256(path)
        assert task.total==path.stat().st_size
        assert (sha256(fixture)==task.digest)==(actual=='mp4')
        assert not list((tmp_path/'.mediaharvester'/task.id).glob('converted-video.mp4'))
    finally:
        manager.close()
        repo.close()


def test_non_mp4_missing_ffmpeg_keeps_original_and_reports_error(tmp_path,monkeypatch,clips):
    fixture=clips('mkv')
    route_clip(monkeypatch,'httpx',fixture)
    monkeypatch.setattr('mediaharvester.media.executable',lambda name: executable(name) if name!='ffmpeg' else None)
    repo,manager=setup_manager(tmp_path)
    try:
        task=enqueue(manager,'httpx','mkv','movie.mkv')
        wait_for(lambda:task.state==State.FAILED)
        assert 'FFmpeg' in task.error and not task.final
        assert not list(tmp_path.glob('*.mp4'))
        assert (tmp_path/'.mediaharvester'/task.id/'payload.part').read_bytes()==fixture.read_bytes()
    finally:
        manager.close()
        repo.close()


def test_pausing_conversion_does_not_publish_partial_output(tmp_path,monkeypatch,clips):
    fixture=clips('mkv')
    route_clip(monkeypatch,'httpx',fixture)
    entered=threading.Event()
    original=FFmpegManager._local_process
    def pause_during_encode(self,args,cancel,*rest,**options):
        if args[0]==executable('ffmpeg'):
            Path(args[-1]).write_bytes(b'partial')
            entered.set()
            assert cancel.wait(5)
            raise InterruptedError('paused')
        return original(self,args,cancel,*rest,**options)
    monkeypatch.setattr(FFmpegManager,'_local_process',pause_during_encode)
    repo,manager=setup_manager(tmp_path)
    try:
        task=enqueue(manager,'httpx','mkv')
        assert entered.wait(6)
        assert task.state==State.POSTPROCESSING
        manager.pause(task.id)
        wait_for(lambda:task.state==State.PAUSED and task.id not in manager.running)
        temp=tmp_path/'.mediaharvester'/task.id
        assert (temp/'payload.part').read_bytes()==fixture.read_bytes()
        assert not (temp/'converted-video.mp4').exists()
        assert not list(tmp_path.glob('*.mp4'))
    finally:
        manager.close()
        repo.close()


@pytest.mark.parametrize('title,ext,expected',[
    ('lesson.MOV','.mov','lesson.mp4'),
    ('lecture.v2','.mkv','lecture.v2.mp4'),
    ('x'*140,'.mkv','x'*136+'.mp4'),
])
def test_mp4_name_keeps_known_extension_and_title(title,ext,expected):
    assert mp4_name(title,ext)==expected


def test_http_download_then_conversion(tmp_path,monkeypatch,clips):
    import httpx
    fixture=clips('webm','libvpx-vp9','libopus')
    transport=httpx.MockTransport(lambda req:httpx.Response(
        200,content=fixture.read_bytes(),headers={'Content-Type':'video/webm','ETag':'"clip"'}))
    monkeypatch.setattr('mediaharvester.download.client',lambda:httpx.Client(transport=transport))
    monkeypatch.setattr('mediaharvester.download.executable',lambda name:None)
    repo,manager=setup_manager(tmp_path)
    try:
        task=enqueue(manager,'httpx','webm','movie.webm')
        wait_for(lambda:task.state in (State.COMPLETED,State.FAILED))
        assert task.state==State.COMPLETED,task.error
        assert Path(task.final).name=='movie.mp4'
        ff=FFmpegManager()
        ff.verify(task.final,threading.Event(),'video')
        ff.verify(task.final,threading.Event(),'audio')
    finally:
        manager.close()
        repo.close()
