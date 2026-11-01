import errno
import json
import threading
from dataclasses import asdict
from pathlib import Path

import pytest
from mediaharvester.config import Settings
from mediaharvester.database import Repository
from mediaharvester.download import DownloadManager
from mediaharvester.models import Media,Task,State,task_status
from mediaharvester.resume import save_ready_media,load_ready_media
from mediaharvester.storage import storage_failure,storage_key
from mediaharvester.worker import fragment_connections,postprocess_event,_run_job
from test_core import FORMATS,wait_for


def setup_manager(tmp_path,**values):
    settings=Settings.defaults.copy(); settings.update(directory=str(tmp_path),**values)
    repo=Repository(tmp_path/'tasks.db')
    return repo,DownloadManager(repo,settings)


def video():
    return asdict(Media('https://example.com/v','','Video','video','mp4',formats=FORMATS,identity='v'))


def test_status_distinguishes_pause_and_hides_stale_completed_phase():
    task=Task(video(),'.',state=State.PAUSING,phase='合并 / 后处理')
    assert '正在暂停' in task_status(task) and '已暂停' not in task_status(task)
    task.state=State.PAUSED
    assert task_status(task)=='已暂停（上次：合并 / 后处理）'
    task.state=State.COMPLETED
    assert task_status(task)=='已完成'
    task.state=State.BLOCKED
    assert task_status(task)=='等待磁盘恢复'


def test_merging_holds_slot_until_pause_finishes(tmp_path,monkeypatch):
    merging=threading.Event(); release=threading.Event(); calls=[]
    def engine(job,cancel,progress,**kwargs):
        calls.append(job)
        progress({'state':'MERGING','phase':'音视频合并','speed':0})
        merging.set()
        assert cancel.wait(5)
        assert release.wait(5)
        raise InterruptedError()
    monkeypatch.setattr('mediaharvester.download.run_job',engine)
    repo,manager=setup_manager(tmp_path,concurrency=1)
    task=manager.add(video(),selector='b')
    try:
        assert merging.wait(5)
        second=manager.add(video(),selector='b')
        assert task.state==State.MERGING and second.state==State.PENDING
        manager.pause(task.id)
        assert task.state==State.PAUSING
        # The occupied slot cannot be reused before the old engine exits.
        assert task.id in manager.running and len(calls)==1
        manager.pause(second.id); release.set()
        wait_for(lambda:task.state==State.PAUSED and task.id not in manager.running)
    finally:
        release.set(); manager.close(); repo.close()


def test_storage_loss_stops_queue_and_late_events(tmp_path,monkeypatch):
    entered=threading.Event(); release=threading.Event()
    def engine(job,cancel,progress,**kwargs):
        entered.set(); assert release.wait(5)
        raise RuntimeError('Unable to write: [WinError 21] The device is not ready')
    monkeypatch.setattr('mediaharvester.download.run_job',engine)
    repo,manager=setup_manager(tmp_path,concurrency=1)
    first=manager.add(video(),selector='b')
    try:
        assert entered.wait(5)
        second=manager.add(video(),selector='b'); release.set()
        wait_for(lambda:first.state==State.BLOCKED and second.state==State.BLOCKED)
        assert first.id not in manager.running or first.state==State.BLOCKED
        assert '磁盘' in first.error and first.attempts==0
        third=manager.add(video(),selector='b')
        wait_for(lambda:third.state==State.BLOCKED)
        assert not third.engine
    finally:
        release.set(); manager.close(); repo.close()


def test_missing_temp_directory_storage_error_is_not_rescheduled(tmp_path,monkeypatch):
    original=Path.mkdir
    def fail(path,*args,**kwargs):
        if '.mediaharvester' in path.parts: raise PermissionError(errno.EACCES,'disk unavailable')
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'mkdir',fail)
    repo,manager=setup_manager(tmp_path)
    task=manager.add(video(),selector='b')
    try:
        wait_for(lambda:task.state==State.BLOCKED and task.id not in manager.running)
        assert task.attempts==0
    finally: manager.close(); repo.close()


@pytest.mark.parametrize('message',[
    '[WinError 21] device not ready','[WinError 433] device missing',
    '[WinError 1393] disk corrupt','[Errno 13] Permission denied','[Errno 28] No space left',
])
def test_storage_error_classification(message):
    assert storage_failure(RuntimeError(message))
    assert not storage_failure(RuntimeError('HTTP Error 403: Forbidden'))
    assert storage_key('E:\\downloads')==storage_key('e:\\other')


def test_ready_media_resumes_verification_without_engine(tmp_path,monkeypatch):
    repo,manager=setup_manager(tmp_path)
    task=Task(video(),str(tmp_path),selector='b',state=State.PAUSED)
    temp=tmp_path/'.mediaharvester'/task.id; temp.mkdir(parents=True)
    source=temp/'media.mp4'; source.write_bytes(b'finished engine output')
    save_ready_media(temp,dict(identity='v',selector='b',audio='',container='mp4'),[str(source)])
    manager.tasks[task.id]=task; repo.save(task)
    def unexpected(*args,**kwargs): raise AssertionError('download must not be restarted')
    monkeypatch.setattr('mediaharvester.download.run_job',unexpected)
    monkeypatch.setattr('mediaharvester.media.FFmpegManager.verify',lambda *args:None)
    try:
        manager.resume(task.id)
        wait_for(lambda:task.state in (State.COMPLETED,State.FAILED))
        assert task.state==State.COMPLETED,task.error
        assert Path(task.final).read_bytes()==b'finished engine output'
    finally: manager.close(); repo.close()


def test_ready_media_rejects_changed_size_and_path_escape(tmp_path):
    source=tmp_path/'media.mp4'; source.write_bytes(b'complete')
    job=dict(identity='v',selector='b')
    save_ready_media(tmp_path,job,[str(source)])
    assert load_ready_media(tmp_path,job)
    source.write_bytes(b'changed file size')
    assert load_ready_media(tmp_path,job) is None
    path=tmp_path/'ready.json'; saved=json.loads(path.read_text())
    saved['files'][0]['name']='../outside.mp4'; path.write_text(json.dumps(saved))
    assert load_ready_media(tmp_path,job) is None


def test_pause_does_not_relabel_failed_or_completed_task(tmp_path):
    repo,manager=setup_manager(tmp_path)
    try:
        for state in (State.FAILED,State.COMPLETED):
            task=Task(video(),str(tmp_path),state=state); manager.tasks[task.id]=task
            manager.pause(task.id)
            assert task.state==state
    finally: manager.close(); repo.close()


def test_fragment_connections_and_real_postprocessing_phase():
    assert fragment_connections({'connections':4})==4
    assert fragment_connections({'connections':99})==16
    assert fragment_connections({'connections':4,'rate':1024})==1
    assert postprocess_event({'postprocessor':'Merger'})['state']=='MERGING'
    assert postprocess_event({'postprocessor':'MoveFiles'})['state']=='POSTPROCESSING'
    assert postprocess_event({'postprocessor':'Merger'})['speed']==0


def test_fast_worker_final_progress_is_drained(monkeypatch):
    class Finished:
        returncode=0
        def __init__(self,args,**kwargs):
            _,result,events=map(Path,args[-3:])
            events.write_text(json.dumps({'downloaded':100,'state':'DOWNLOADING'})+'\n'+json.dumps({'state':'MERGING','speed':0})+'\n')
            result.write_text(json.dumps({'files':[]}))
        def poll(self): return 0
    monkeypatch.setattr('mediaharvester.worker.subprocess.Popen',Finished)
    monkeypatch.setattr('mediaharvester.worker.attach_job',lambda proc:None)
    monkeypatch.setattr('mediaharvester.worker.release_job',lambda proc:None)
    events=[]
    _run_job({},threading.Event(),events.append)
    assert events==[{'downloaded':100,'state':'MERGING','speed':0}]


def test_recovered_commit_hash_can_be_paused(tmp_path,monkeypatch):
    entered=threading.Event()
    def slow_hash(path,cancel=None):
        assert cancel is not None
        entered.set()
        assert cancel.wait(5)
        raise InterruptedError('paused hash')
    monkeypatch.setattr('mediaharvester.download.sha256',slow_hash)
    repo,manager=setup_manager(tmp_path)
    task=Task(video(),str(tmp_path),state=State.PAUSED)
    temp=tmp_path/'.mediaharvester'/task.id; temp.mkdir(parents=True)
    final=tmp_path/'finished.mp4'; final.write_bytes(b'finished')
    (temp/'commit.json').write_text(json.dumps({'path':str(final),'digest':'hash'}))
    manager.tasks[task.id]=task; repo.save(task)
    try:
        manager.resume(task.id)
        assert entered.wait(5)
        assert task.state==State.VERIFYING
        manager.pause(task.id)
        wait_for(lambda:task.state==State.PAUSED)
        assert final.read_bytes()==b'finished'
    finally: manager.close(); repo.close()


def test_completed_task_on_disconnected_disk_waits_for_storage(tmp_path):
    repo=Repository(tmp_path/'tasks.db')
    missing=tmp_path/'disconnected'
    task=Task(video(),str(missing),state=State.COMPLETED,final=str(missing/'video.mp4'))
    repo.save(task)
    manager=DownloadManager(repo,Settings.defaults.copy())
    try:
        assert manager.tasks[task.id].state==State.BLOCKED
        assert '磁盘' in manager.tasks[task.id].error
        assert not missing.exists()
    finally: manager.close(); repo.close()
