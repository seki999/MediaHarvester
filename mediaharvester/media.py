import errno
import json
import os
import subprocess
from pathlib import Path
from .config import executable
from .worker import kill_tree
from .processes import attach_job,release_job

# Local containers only: no network protocols, playlists or concat scripts.
MEDIA_FORMATS='mov,matroska,webm,ogg,mp3,flac,wav,mpegts,aac,avi,flv,asf,mpeg,m4v'
VIDEO_SUFFIXES={'.mp4','.m4v','.mov','.qt','.mkv','.webm','.avi','.flv','.wmv','.asf',
                '.ts','.m2ts','.mts','.mpeg','.mpg','.vob','.3gp','.3g2','.ogv','.f4v'}

def mp4_name(name, source_extension):
    path=Path(name)
    suffix=path.suffix.lower()
    stem=path.stem if suffix and (suffix in VIDEO_SUFFIXES or suffix==source_extension) else name
    return (stem[:136].rstrip(' .') or 'media')+'.mp4'


class FFmpegManager:
    def convert_audio(self,source,temp,codec,cancel):
        ffmpeg=executable('ffmpeg')
        if not ffmpeg: raise ValueError('音频转换需要 FFmpeg；请安装并加入 PATH')
        encoders={'mp3':'libmp3lame','m4a':'aac','opus':'libopus'}
        if codec not in encoders: raise ValueError('不支持的音频格式')
        output=Path(temp)/('converted.'+codec)
        proc=subprocess.Popen([ffmpeg,'-nostdin','-y','-v','error','-protocol_whitelist','file,pipe',
            '-format_whitelist','mov,matroska,webm,ogg,mp3,flac,wav,mpegts,aac',
            '-i',str(source),'-vn','-c:a',encoders[codec],str(output)],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if __import__('os').name=='nt' else 0)
        attach_job(proc)
        try:
            while proc.poll() is None:
                if cancel.wait(.1): raise InterruptedError('音频转换已暂停')
            if proc.returncode or not output.exists() or not output.stat().st_size:
                raise ValueError('FFmpeg 音频转换失败，请确认源文件包含音频轨')
            return output
        finally:
            if proc.poll() is None: kill_tree(proc)
            release_job(proc)
    def _local_process(self,args,cancel,interrupted,timeout=None):
        if cancel.is_set(): raise InterruptedError(interrupted)
        options={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {'start_new_session':True}
        proc=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**options)
        try:
            attach_job(proc)
            # Drain both pipes while waiting. Waiting for exit before reading can
            # deadlock on a verbose FFmpeg failure or a file with many streams.
            remaining=timeout
            while True:
                if cancel.is_set(): raise InterruptedError(interrupted)
                interval=.1 if remaining is None else min(.1,remaining)
                try:
                    stdout,stderr=proc.communicate(timeout=interval)
                except subprocess.TimeoutExpired:
                    if remaining is not None:
                        remaining-=interval
                        if remaining<=0: raise TimeoutError('媒体校验超时')
                else:
                    if cancel.is_set(): raise InterruptedError(interrupted)
                    return proc.returncode,stdout,stderr
        finally:
            try:
                if proc.poll() is None: kill_tree(proc)
            finally:
                release_job(proc)

    def probe(self,path,cancel):
        probe=executable('ffprobe')
        if not probe: return None
        rc,stdout,_=self._local_process([probe,'-v','error','-protocol_whitelist','file,pipe',
            '-format_whitelist',MEDIA_FORMATS,
            '-show_entries','stream=codec_type,codec_name,pix_fmt:stream_disposition=attached_pic:format=format_name:format_tags=major_brand',
            '-of','json',str(path)],cancel,'媒体验证已暂停',timeout=30)
        if rc: raise ValueError('FFprobe 媒体验证失败，文件不是有效媒体')
        return json.loads(stdout)

    def video_conversion(self,source,extension,cancel):
        """Return encoding arguments for a non-MP4 video, otherwise None."""
        metadata=self.probe(source,cancel)
        if metadata is None:
            # Direct downloads are saved as payload.part; use their advertised
            # extension only when FFprobe isn't installed.
            if extension=='.mp4': return None
            video={}; audio=[]
        else:
            streams=metadata.get('streams',[])
            video=next((s for s in streams if s.get('codec_type')=='video'
                        and not s.get('disposition',{}).get('attached_pic')),None)
            if video is None: raise ValueError('下载文件没有预期媒体轨道')
            audio=[s for s in streams if s.get('codec_type')=='audio']
            fmt=metadata.get('format',{})
            brand=fmt.get('tags',{}).get('major_brand','').strip().lower()
            if 'mp4' in fmt.get('format_name','').split(',') and (
                brand.startswith(('iso','mp4')) or brand in {'avc1','dash','msnv','m4v','f4v','cmfc','cmfs'}
                or (not brand and extension=='.mp4')
            ):
                return None
        # Keep compatible streams losslessly; otherwise produce broadly
        # playable H.264/AAC rather than just changing the filename.
        video_args=(['-c:v','copy'] if video.get('codec_name')=='h264' and video.get('pix_fmt')=='yuv420p'
                    else ['-c:v','libx264','-preset','fast','-crf','18','-pix_fmt','yuv420p',
                          '-vf','pad=ceil(iw/2)*2:ceil(ih/2)*2'])
        return video_args+['-c:a','copy' if audio and all(s.get('codec_name')=='aac' for s in audio) else 'aac']

    def convert_video(self,source,temp,encoding,cancel,require_audio=False):
        ffmpeg=executable('ffmpeg')
        if not ffmpeg:
            raise ValueError('自动转换 MP4 需要 FFmpeg；请安装并加入 PATH，或放到 tools 文件夹。源文件已保留。')
        output=Path(temp)/'converted-video.mp4'
        output.unlink(missing_ok=True)
        try:
            rc,_,stderr=self._local_process([ffmpeg,'-nostdin','-y','-v','error',
                '-protocol_whitelist','file,pipe','-format_whitelist',MEDIA_FORMATS,
                '-i',str(source),'-map','0:V:0','-map','0:a' if require_audio else '0:a?',
                *encoding,'-movflags','+faststart','-f','mp4',str(output)],cancel,'MP4 转换已暂停')
            if rc or not output.is_file() or not output.stat().st_size:
                if b'no space left on device' in stderr.lower():
                    raise OSError(errno.ENOSPC,'视频转换时磁盘空间不足')
                raise ValueError('FFmpeg 转换 MP4 失败，源文件已保留。请检查文件和 FFmpeg 的 H.264/AAC 编码支持后重试。')
            return output
        except BaseException:
            try: output.unlink(missing_ok=True)
            except OSError: pass
            raise

    def verify(self,path,cancel,kind):
        metadata=self.probe(path,cancel)
        if metadata is None: return  # Transport length/hash checks still apply.
        streams=metadata.get('streams',[])
        if not any(s.get('codec_type')==kind for s in streams):
            raise ValueError('下载文件没有预期媒体轨道')
