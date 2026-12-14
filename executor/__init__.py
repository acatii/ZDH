"""executor：ActionIntent → InputCommand 的非阻塞执行层。只经 InputBackend 下发指令。"""

from executor.executor import Executor

__all__ = ["Executor"]
