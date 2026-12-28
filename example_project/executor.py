"""
An example GOALS_EXECUTOR: work runs in processes with limited memory.
Don't import models here. Processes import this module before setting Django up.
"""
import resource
from concurrent.futures import Executor, ProcessPoolExecutor
from multiprocessing import get_context

import django


MEMORY_LIMIT = 512 * 1024 * 1024


def create_executor(max_workers: int) -> Executor:
    return ProcessPoolExecutor(max_workers, mp_context=get_context('spawn'), initializer=set_up_process)


def set_up_process() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    django.setup()
