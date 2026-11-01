from dataclasses import dataclass, field, asdict
from enum import StrEnum
import uuid

class State(StrEnum):
    PENDING='PENDING'
    ANALYZING='ANALYZING'
    READY='READY'
    DOWNLOADING='DOWNLOADING'
    PAUSING='PAUSING'
    PAUSED='PAUSED'
    WAITING_RETRY='WAITING_RETRY'
    MERGING='MERGING'
    POSTPROCESSING='POSTPROCESSING'
    BLOCKED='BLOCKED'
    VERIFYING='VERIFYING'
    COMPLETED='COMPLETED'
    FAILED='FAILED'
    CANCELLED='CANCELLED'


STATE_LABELS={
    State.PENDING:'排队中',State.ANALYZING:'解析中',State.READY:'准备就绪',
    State.DOWNLOADING:'下载中',State.PAUSING:'正在暂停（等待引擎退出）',State.PAUSED:'已暂停',
    State.WAITING_RETRY:'等待重试',State.MERGING:'合并中',State.POSTPROCESSING:'后处理中',
    State.VERIFYING:'校验中',State.COMPLETED:'已完成',State.FAILED:'失败',
    State.CANCELLED:'已取消',State.BLOCKED:'等待磁盘恢复',
}


def task_status(task):
    label=STATE_LABELS.get(task.state,str(task.state))
    if task.state in (State.DOWNLOADING,State.MERGING,State.POSTPROCESSING,State.VERIFYING) and task.phase:
        return label+' · '+task.phase
    if task.state==State.PAUSED and task.phase:
        return label+'（上次：'+task.phase+'）'
    return label

@dataclass
class Media:
    url: str
    page: str
    title: str
    kind: str
    ext: str = ''
    size: int = 0
    width: int = 0
    height: int = 0
    thumbnail: str = ''
    source: str = ''
    duration: float = 0
    formats: list = field(default_factory=list)
    identity: str = ''
    headers: dict = field(default_factory=dict)
    auth: dict = field(default_factory=dict)

@dataclass
class Task:
    media: dict
    directory: str
    selector: str = ''
    audio: str = ''
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = State.PENDING
    downloaded: int = 0
    total: int = 0
    speed: float = 0
    error: str = ''
    attempts: int = 0
    etag: str = ''
    modified: str = ''
    final: str = ''
    digest: str = ''
    engine: str = ''
    phase: str = ''
    cancel_requested: bool = False
    updated: float = 0
    def dict(self):
        return asdict(self)
