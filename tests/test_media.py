import subprocess
import threading
import pytest
from mediaharvester.config import executable
from mediaharvester.media import FFmpegManager

def test_real_audio_conversion_and_verification(tmp_path):
    ffmpeg=executable('ffmpeg')
    if not ffmpeg or not executable('ffprobe'): pytest.skip('Optional FFmpeg not installed')
    source=tmp_path/'tone.wav'
    subprocess.run([ffmpeg,'-nostdin','-y','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.3',str(source)],check=True)
    manager=FFmpegManager(); cancel=threading.Event()
    result=manager.convert_audio(source,tmp_path,'mp3',cancel)
    assert result.suffix=='.mp3' and result.stat().st_size>0
    manager.verify(result,cancel,'audio')

def test_invalid_media_rejected(tmp_path):
    if not executable('ffprobe'): pytest.skip('Optional FFprobe not installed')
    bad=tmp_path/'bad.mp4'; bad.write_text('<html>expired</html>')
    with pytest.raises(ValueError): FFmpegManager().verify(bad,threading.Event(),'video')


def test_real_ytdlp_ffmpeg_merge_and_status(tmp_path):
    from yt_dlp import YoutubeDL
    from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
    from mediaharvester.worker import postprocess_event
    ffmpeg=executable('ffmpeg')
    if not ffmpeg or not executable('ffprobe'): pytest.skip('Optional FFmpeg not installed')
    video=tmp_path/'video.mp4'; audio=tmp_path/'audio.m4a'; output=tmp_path/'merged.mp4'
    subprocess.run([ffmpeg,'-nostdin','-y','-v','error','-f','lavfi','-i','color=c=blue:s=160x90:d=0.4','-an','-c:v','libx264',str(video)],check=True)
    subprocess.run([ffmpeg,'-nostdin','-y','-v','error','-f','lavfi','-i','sine=duration=0.4','-c:a','aac',str(audio)],check=True)
    events=[]
    with YoutubeDL({'quiet':True,'ffmpeg_location':str(__import__('pathlib').Path(ffmpeg).parent)}) as ydl:
        merger=FFmpegMergerPP(ydl)
        merger.add_progress_hook(lambda d:events.append(postprocess_event(d)))
        merger.run({'filepath':str(output),'ext':'mp4','__files_to_merge':[str(video),str(audio)],
                    'requested_formats':[{'vcodec':'h264','acodec':'none','protocol':'https','filepath':str(video)},
                                         {'vcodec':'none','acodec':'aac','protocol':'https','filepath':str(audio)}]})
    assert events and all(e['state']=='MERGING' and e['speed']==0 for e in events)
    manager=FFmpegManager()
    manager.verify(output,threading.Event(),'video')
    manager.verify(output,threading.Event(),'audio')
