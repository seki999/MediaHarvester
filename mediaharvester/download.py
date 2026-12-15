import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from PIL import Image
from .models import Task, State
from .security import client
from .files import publish, sha256, safe_name
from .worker import run_job
from .config import executable
from .storage import storage_key

log=logging.getLogger(__name__)
TERMINAL={State.COMPLETED,State.CANCELLED}

class HttpBackend:
    def download(self, task, temp, cancel, update, settings):
        part=temp/'payload.part'
        offset=part.stat().st_size if part.exists() else 0
        headers={k:v for k,v in task.media.get('headers',{}).items()
                 if k.lower() in ('referer','user-agent')}
        validator=task.etag if task.etag and not task.etag.startswith('W/') else task.modified
        if offset and validator:
            headers.update({'Range':f'bytes={offset}-','If-Range':validator})
        elif offset:
            offset=0  # Without a validator, bytes cannot safely be appended.
        with client() as c, c.stream('GET',task.media['url'],headers=headers) as r:
            etag=r.headers.get('etag','')
            modified=r.headers.get('last-modified','')
            if r.status_code==416:
                match=re.fullmatch(r'bytes \*/(\d+)',r.headers.get('content-range',''))
                same=etag==task.etag if task.etag else modified==task.modified and bool(modified)
                if match and offset==int(match[1]) and same:
                    task.downloaded=task.total=offset
                    update()
                    return part
                task.etag=task.modified=''
                part.unlink(missing_ok=True)
                raise OSError('Range 无效，已准备安全重新下载')
            r.raise_for_status()
            if r.status_code==206:
                match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',r.headers.get('content-range',''))
                if not match or int(match[1])!=offset or 'Range' not in headers:
                    raise OSError('服务器返回无效 Content-Range')
                same=etag==task.etag if task.etag else modified==task.modified and bool(modified)
                if not same:
                    task.etag=task.modified=''
                    part.unlink(missing_ok=True)
                    raise OSError('媒体验证标识改变，已准备安全重新下载')
                task.total=int(match[3])
            else:
                offset=0
                task.total=int(r.headers.get('content-length') or 0)
            task.etag,task.modified=etag,modified
            task.downloaded=offset
            update()
            started,last=time.monotonic(),time.monotonic()
            with part.open('ab' if offset else 'wb') as f:
                for chunk in r.iter_bytes(64*1024):
                    if cancel.is_set():
                        f.flush(); os.fsync(f.fileno())
                        raise InterruptedError('下载已暂停')
                    f.write(chunk)
                    task.downloaded+=len(chunk)
                    elapsed=max(time.monotonic()-started,.001)
                    task.speed=(task.downloaded-offset)/elapsed
                    rate=settings.get('rate',0)
                    if rate:
                        wait=(task.downloaded-offset)/rate-elapsed
                        if wait>0 and cancel.wait(wait):
                            f.flush(); os.fsync(f.fileno())
                            raise InterruptedError('下载已暂停')
                    if time.monotonic()-last>.4:
                        f.flush(); os.fsync(f.fileno()); update(); last=time.monotonic()
                f.flush(); os.fsync(f.fileno())
            if cancel.is_set():
                raise InterruptedError('下载已暂停')
            if task.total and task.downloaded!=task.total:
                raise OSError('下载数据长度不完整')
            if not task.downloaded:
                raise OSError('服务器返回空文件')
            update()
        return part

class DownloadManager:
    def __init__(self, repository, settings, notify=lambda t:None):
        self.repo,self.settings,self.notify=repository,settings,notify
        self.lock=threading.RLock()
        self.publish_lock=threading.Lock()
        self.tasks={t.id:t for t in repository.all()}
        self.running={}
        self.blocked_directories=set()
        self.closed=False
        self.pool=ThreadPoolExecutor(max_workers=16,thread_name_prefix='download')
        for task in self.tasks.values():
            if task.state==State.BLOCKED: self.blocked_directories.add(storage_key(task.directory))
            if task.cancel_requested and task.state!=State.COMPLETED:
                task.state=State.CANCELLED; self.repo.save(task)
            if task.state not in TERMINAL | {State.FAILED,State.PAUSED,State.BLOCKED}:
                task.state=State.PENDING if settings['auto_resume'] else State.PAUSED
                task.speed=0
                self.repo.save(task)
            if task.state==State.COMPLETED:
                from .storage import storage_failure
                try:
                    if not task.final or not Path(task.final).exists():
                        if not Path(task.directory).exists():
                            task.state=State.BLOCKED; task.error='下载磁盘未连接，请重新连接后点继续'
                            self.blocked_directories.add(storage_key(task.directory))
                        else:
                            task.state=State.FAILED; task.error='已完成文件不存在，请检查是否被移动或删除'
                        self.repo.save(task)
                    elif task.total and Path(task.final).stat().st_size!=task.total:
                        task.state=State.FAILED; task.error='已完成文件长度改变，请手动检查后重试'
                        self.repo.save(task)
                except OSError as exc:
                    if not storage_failure(exc): raise
                    task.state=State.BLOCKED; task.speed=0
                    task.error='下载磁盘不可用或文件系统错误，请检查磁盘后点继续'
                    self.blocked_directories.add(storage_key(task.directory)); self.repo.save(task)
        self.scheduler=threading.Thread(target=self._schedule,daemon=True)
        self.scheduler.start()
    def add(self, media, selector='',audio=''):
        task=Task(media=media,directory=self.settings['directory'],selector=selector,audio=audio)
        with self.lock:
            self.tasks[task.id]=task
            self.repo.save(task)
        return task
    def _schedule(self):
        while not self.closed:
            with self.lock:
                for task in list(self.tasks.values()):
                    if len(self.running)>=self.settings['concurrency']:
                        break
                    if task.state==State.PENDING and storage_key(task.directory) in self.blocked_directories:
                        task.state=State.BLOCKED; task.error='下载磁盘不可用，请重新连接后点继续'; self.save(task)
                    if task.state==State.PENDING and task.id not in self.running:
                        event=threading.Event()
                        self.running[task.id]=event
                        self.pool.submit(self._execute,task,event)
            time.sleep(.2)
    def save(self, task):
        self.repo.save(task)
    def block_storage(self,task,reason):
        with self.lock:
            self.blocked_directories.add(storage_key(task.directory))
            for other in self.tasks.values():
                if storage_key(other.directory)!=storage_key(task.directory) or other.state in TERMINAL | {State.PAUSED,State.FAILED}:
                    continue
                other.error='下载磁盘不可用或无法写入，请重新连接并检查空间、权限后点继续。'+reason
                other.speed=0
                if other.id in self.running and other.id!=task.id:
                    other.state=State.PAUSING; self.running[other.id].set()
                else: other.state=State.BLOCKED
                self.save(other)
            task.state=State.BLOCKED; task.speed=0
            task.error='下载磁盘不可用或无法写入，请重新连接并检查空间、权限后点继续。'+reason
            self.save(task)
    def _execute(self, task, cancel):
        temp=Path(task.directory)/'.mediaharvester'/task.id
        try:
            while True:
                try:
                    if cancel.is_set(): raise InterruptedError()
                    temp.mkdir(parents=True,exist_ok=True)
                    task.state=State.DOWNLOADING
                    task.error=''
                    self.save(task)
                    # Commit journal bridges a crash between rename and database commit.
                    journal=temp/'commit.json'
                    if journal.exists():
                        import json
                        commit=json.loads(journal.read_text('utf-8'))
                        final=Path(commit['path'])
                        task.state=State.VERIFYING; task.phase='恢复完成记录，校验文件'; task.speed=0; self.save(task)
                        if final.exists() and sha256(final,cancel)==commit['digest']:
                            task.final=str(final); task.digest=commit['digest']; task.state=State.COMPLETED
                            task.downloaded=task.total=final.stat().st_size; task.speed=0; task.phase=''
                            self.save(task); return
                    extracted=bool(task.selector and task.media.get('formats'))
                    separate_tracks=extracted and '+' in task.selector
                    video=task.media['kind']=='video' and not task.audio
                    if extracted:
                        task.engine='yt-dlp'
                        if ('+' in task.selector or task.audio) and not executable('ffmpeg'):
                            raise ValueError('需要 FFmpeg；请安装并加入 PATH，或放到 tools 文件夹')
                        def progress(data):
                            with self.lock:
                                if cancel.is_set(): return
                                for key in ('state','downloaded','total','speed','phase'):
                                    if key in data: setattr(task,key,data[key])
                                self.save(task)
                        job=dict(action='download',url=task.media['url'],selector=task.selector,referer=task.media.get('headers',{}).get('Referer',''),
                                            identity=task.media['identity'],temp=str(temp),audio=task.audio,
                                            rate=self.settings['rate'],subtitles=self.settings['subtitles'],
                                            connections=self.settings['connections'],
                                            thumbnail=self.settings['thumbnail'],cookie_file=self.settings.get('cookie_file',''),browser_cookie=task.media.get('auth',{}),auto_browser_cookies=self.settings.get('auto_browser_cookies',False),cookie_browser=self.settings.get('cookie_browser','auto'),container=self._container(task))
                        from .resume import load_ready_media
                        result=load_ready_media(temp,job) or run_job(job,cancel,progress,timeout=0)
                        if len(result['files'])!=1:
                            raise ValueError('媒体引擎没有产生唯一完整文件')
                        source=Path(result['files'][0])
                        title=safe_name(task.media['title'])
                        if self.settings.get('naming')=='site': title=safe_name(task.media['source']+' - '+title)
                        elif self.settings.get('naming')=='date': title=time.strftime('%Y-%m-%d')+' - '+title
                        name=title if video or title.lower().endswith(source.suffix.lower()) else title+source.suffix
                    else:
                        if executable('aria2c') and task.media['kind']!='image':
                            from .aria2 import Aria2Backend
                            task.engine='aria2'
                            source=Aria2Backend().download(task,temp,cancel,lambda:self.save(task),self.settings)
                        else:
                            task.engine='httpx'
                            source=HttpBackend().download(task,temp,cancel,lambda:self.save(task),self.settings)
                        name=safe_name(task.media['title'])
                        if not video and '.' not in name: name+='.'+task.media['ext']
                        if task.audio:
                            from .media import FFmpegManager
                            task.state=State.MERGING; task.phase='转换音频'; self.save(task)
                            source=FFmpegManager().convert_audio(source,temp,task.audio,cancel)
                            name=str(Path(name).with_suffix('.'+task.audio))
                    if cancel.is_set(): raise InterruptedError()
                    original=None
                    if video:
                        from .media import FFmpegManager, mp4_name
                        ff=FFmpegManager()
                        extension=source.suffix.lower()
                        if not extracted:
                            extension='.'+str(task.media.get('ext') or '').lower().lstrip('.')
                        task.state=State.VERIFYING; task.phase='识别视频格式'; task.speed=0; self.save(task)
                        encoding=ff.video_conversion(source,extension,cancel)
                        if encoding is not None:
                            task.state=State.POSTPROCESSING; task.phase='转换为 MP4'; self.save(task)
                            original=source
                            source=ff.convert_video(source,temp,encoding,cancel,require_audio=separate_tracks)
                        name=mp4_name(name,extension)
                    task.state=State.VERIFYING
                    task.phase='检查媒体轨道与文件完整性'; task.speed=0
                    self.save(task)
                    if task.media['kind']=='image':
                        with Image.open(source) as image:
                            extension=(image.format or '').lower().replace('jpeg','jpg')
                            image.verify()
                        if extension:
                            task.media['ext']=extension
                            name=str(Path(name).with_suffix('.'+extension))
                    elif video:
                        if original is not None: ff.verify(source,cancel,'video')
                        if separate_tracks: ff.verify(source,cancel,'audio')
                    elif task.media.get('ext')!='bin':
                        from .media import FFmpegManager
                        FFmpegManager().verify(source,cancel,'audio' if task.audio else task.media['kind'])
                    if source.stat().st_size==0: raise ValueError('空文件')
                    task.digest=sha256(source,cancel)
                    # Deduplication and commit form one critical section: simultaneous
                    # tasks with identical bytes must not publish two files.
                    with self.publish_lock:
                        if cancel.is_set(): raise InterruptedError()
                        if self.settings['deduplicate'] and task.media['kind']=='image':
                            duplicate=next((t for t in self.tasks.values() if t.id!=task.id and t.state==State.COMPLETED and t.digest==task.digest and Path(t.final).exists()),None)
                            if duplicate:
                                source.unlink(); task.final=duplicate.final
                            else:
                                task.final=self._commit(source,task,temp,name)
                        else:
                            task.final=self._commit(source,task,temp,name)
                        task.state=State.COMPLETED; task.speed=0; task.phase=''
                        task.downloaded=task.total=Path(task.final).stat().st_size
                        self.save(task)
                    # If post-processing failed or was paused, keep the original
                    # temp payload for retry. Remove it only after durable publish.
                    if original is not None and original.parent==temp:
                        try: original.unlink(missing_ok=True)
                        except OSError: log.warning('Could not clean up source for task %s',task.id)
                    self.notify(task)
                    break
                except InterruptedError:
                    if task.state!=State.CANCELLED:
                        task.state=State.BLOCKED if storage_key(task.directory) in self.blocked_directories else State.PAUSED
                    task.speed=0; self.save(task); break
                except Exception as exc:
                    task.speed=0
                    task.error=re.sub(r'https?://\S+','[URL]',str(exc))[:800]
                    log.warning('Task %s: %s',task.id,task.error)
                    from .storage import storage_failure
                    if storage_failure(exc):
                        self.block_storage(task,task.error); break
                    task.attempts+=1
                    if isinstance(exc,(ValueError,RuntimeError)) or task.attempts>self.settings['retries']:
                        task.state=State.FAILED; self.save(task); break
                    task.state=State.WAITING_RETRY; self.save(task)
                    if cancel.wait(min(60,self.settings['retry_delay']*2**(task.attempts-1))):
                        if task.state!=State.CANCELLED:
                            task.state=State.BLOCKED if storage_key(task.directory) in self.blocked_directories else State.PAUSED
                        self.save(task); break
        finally:
            with self.lock:
                if task.cancel_requested and task.state!=State.COMPLETED:
                    task.state=State.CANCELLED; task.speed=0; self.save(task)
                self.running.pop(task.id,None)
    def _commit(self, source,task,temp,name):
        import json
        # Native engines close their files, but close alone does not flush disk caches.
        with source.open('r+b') as stream: os.fsync(stream.fileno())
        # Reserve the destination to make journal recovery deterministic without overwrites.
        directory=Path(task.directory)
        base=directory/safe_name(name)
        for i in range(10000):
            target=base if i==0 else base.with_name(f'{base.stem} ({i}){base.suffix}')
            try:
                fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
                os.close(fd); break
            except FileExistsError: continue
        else: raise OSError('重名文件过多')
        journal=temp/'commit.json'
        with journal.open('w',encoding='utf-8') as stream:
            json.dump({'path':str(target),'digest':task.digest},stream)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(source,target)
        # Keep downloaded subtitles and thumbnails alongside the final media.
        for sidecar in temp.glob('media.*'):
            if sidecar.is_file() and sidecar!=source and sidecar.suffix.lower() in ('.jpg','.png','.webp','.vtt','.srt','.ass'):
                suffix=sidecar.name[len('media'):]
                publish(sidecar,directory,target.stem+suffix)
        return str(target)
    def _container(self,task):
        requested=self.settings.get('container','mp4')
        selected=[f for f in task.media.get('formats',[]) if str(f.get('format_id')) in task.selector.split('+')]
        if requested=='mp4':
            if any(f.get('ext') not in ('mp4','m4a') for f in selected):
                return 'mkv'
        if requested=='webm' and any(f.get('ext') not in ('webm','opus') for f in selected):
            return 'mkv'
        return requested
    def pause(self,id):
        with self.lock:
            task=self.tasks[id]
            if task.state in TERMINAL | {State.FAILED,State.BLOCKED}: return
            if id in self.running:
                task.state=State.PAUSING; self.running[id].set()
            elif task.state not in TERMINAL: task.state=State.PAUSED
            self.save(task)
    def resume(self,id):
        with self.lock:
            task=self.tasks[id]
            if id not in self.running and task.state not in TERMINAL:
                self.blocked_directories.discard(storage_key(task.directory))
                task.state=State.PENDING; task.attempts=0; task.error=''; task.phase=''; self.save(task)
    def cancel(self,id):
        with self.lock:
            task=self.tasks[id]
            if task.state==State.COMPLETED: return
            task.cancel_requested=True
            task.state=State.CANCELLED
            if id in self.running: self.running[id].set()
            self.save(task)
    def delete(self,id):
        with self.lock:
            if id in self.running: return False
            self.repo.delete(id); self.tasks.pop(id,None); return True
    def close(self):
        self.closed=True
        self.scheduler.join()
        with self.lock:
            for event in self.running.values(): event.set()
        self.pool.shutdown(wait=True)
