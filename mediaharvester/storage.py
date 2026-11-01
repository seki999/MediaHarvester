"""Recognize local storage failures without confusing HTTP permissions with disk errors."""
import errno
import re
from pathlib import PureWindowsPath


def storage_key(directory):
    return PureWindowsPath(directory).drive.casefold() or directory


def storage_failure(exc):
    if isinstance(exc,OSError):
        if getattr(exc,'winerror',None) in (3,5,19,21,55,112,433,1117,1167,1392,1393):
            return True
        if exc.errno in (errno.EACCES,errno.EPERM,errno.ENOSPC,errno.EROFS,errno.EIO,errno.ENODEV):
            return True
    message=str(exc)
    return bool(re.search(r'\[WinError (?:3|5|19|21|55|112|433|1117|1167|1392|1393)\]|\[Errno (?:1|5|13|19|28|30)\]',message))
