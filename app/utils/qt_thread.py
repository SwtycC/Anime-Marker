"""QThread 的三条保命约定。

**① 每个线程必须有名字。**

Qt 6 里销毁运行中的 QThread 不是警告，是 `qFatal`（`__fastfail`，退出码
`0xC0000409`）：没有堆栈，也不进事件查看器。唯一线索是那句
`QThread: Destroyed while thread '' is still running` —— 引号里就是
`objectName`。`NamedThread` 自动把类名设进去，出事时能直接看出是谁。

**② 引用要留到 `finished`，不能留到 `done`。**

`done` 是 `run()` 内部发的信号，那时线程还在跑；此时摘掉最后一份引用会
析构对象 → 撞上①。`finished` 是线程真正结束后才发的，所以用
`retire_worker` 挂在它上面。范本见 `core/rss_service.py` 的 `PollWorker`。

**③ 退出时兜底：还有线程在跑就直接结束进程。**

`wait(ms)` 超时是常态：HTTP 会按 `Retry` 重试，DNS 更不受 `timeout`
约束。超时后线程还活着，`QmlApp` 析构时 Qt 就会撞上①。`terminate()` 不能
用（可能把数据库锁留死），所以 `QmlApp.shutdown()` 最后一步调用
`force_exit_if_threads_running()`：仍有 `NamedThread` 在跑就记一条带线程名
的 warning、flush 日志、`os._exit(0)`。库已 `close()`，最多丢一条后台结果，
不会损坏。
"""

from __future__ import annotations

import logging
import os
import threading
import weakref
from typing import Any

from PySide6.QtCore import QThread

log = logging.getLogger(__name__)

#: 当前存活的 NamedThread（弱引用：不延长对象寿命，只用来"点名"）。
#:
#: 为什么需要自己登记：Qt 没有"列出所有 QThread"的 API。而在退出兜底时，
#: 光检查某一个桥接层持有的 `_worker` 是不够的 —— 任何后台线程都可能卡在
#: 网络上（扫描 / RSS / 排名 / 补传……），漏掉一个照样 `qFatal`。
#:
#: 用 `WeakSet` 而不是强引用：登记表只负责**发现**，不负责保管。线程对象
#: 该什么时候析构仍由桥接层按约定②决定；这里多拿一份强引用反而会改变
#: `retire_worker` 的时序。
_live_threads: "weakref.WeakSet[NamedThread]" = weakref.WeakSet()
_live_lock = threading.Lock()


class NamedThread(QThread):
    """QThread 子类基类：自动把**类名**设成线程名（见模块说明①）。

    用法与 QThread 完全一样，只是把基类换掉：

        class PollWorker(NamedThread):
            def __init__(self, db, ...):
                super().__init__()          # 父类/参数照旧
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.setObjectName(type(self).__name__)
        # 登记进退出兜底的名单（约定③）。只存弱引用，不影响析构时机。
        with _live_lock:
            _live_threads.add(self)


def retire_worker(holder: Any, attr: str, worker: QThread) -> None:
    """线程**真正结束**后摘引用 + 交还 Qt 回收 —— **只能挂在 `finished` 上**。

        自建时：w.finished.connect(lambda: retire_worker(self, "_x_worker", w))

    为什么不能挂在 `done` 上、为什么必须是 `finished`：见模块说明②。

    `is not worker` 那层判断是为了**不误伤后来者**：`finished` 与
    `deleteLater` 都是排队投递的，时序可能与"又起了新线程"交错。
    """
    try:
        if getattr(holder, attr, None) is not worker:
            return
        setattr(holder, attr, None)
        worker.deleteLater()
    except RuntimeError:            # pragma: no cover - C++ 对象已被回收
        pass


def running_threads() -> list[QThread]:
    """当前仍在运行的 `NamedThread`（退出兜底用，约定③）。

    `WeakSet` 可能在遍历时被其它线程修改，先加锁取快照再逐个查；
    `isRunning()` 对已被 Qt 回收的 C++ 对象会抛 `RuntimeError`，
    那种对象自然不算"在跑"。
    """
    with _live_lock:
        candidates = list(_live_threads)
    out: list[QThread] = []
    for t in candidates:
        try:
            if t.isRunning():
                out.append(t)
        except RuntimeError:        # pragma: no cover - C++ 对象已被回收
            pass
    return out


def force_exit_if_threads_running() -> None:
    """退出最后一步：若仍有后台线程在跑，**直接结束进程**（约定③）。

    `QmlApp.shutdown()` 在 `db.close()` 之后、返回之前调用。没有线程在跑
    时什么都不做，走正常退出；有线程在跑时：

        1. 记 warning，把线程名写进日志（`EpisodeRefillWorker` 之类）；
        2. `logging.shutdown()` 把日志 flush 并关闭（`os._exit` 不会触发
           常规的 atexit / 解释器收尾，不手动 flush 可能丢最后几行）；
        3. `os._exit(0)` —— 绕过 Python 解释器收尾，也绕过 Qt 析构。

    **退出码故意用 0**：对用户来说这是一次正常关闭（窗口已关、数据库已
    关闭），不该显示成错误；后台线程没跑完这件事只对排查有意义，所以
    留在日志里。抛下的工作由各自的调度器下次重做（例如补全的网络失败
    退避、扫描的下次启动补偿）。

    不覆盖 `QThreadPool` 里的 `QRunnable`：那类线程由 Qt 在线程池析构时
    自行等待，不会触发 `qFatal`（最坏是退出慢一点）。
    """
    left = running_threads()
    if not left:
        return
    names = ", ".join(t.objectName() or "?" for t in left)
    log.warning("退出时仍有 %s 个后台线程未结束：%s —— 直接结束进程"
                "（避免 Qt 析构运行中的 QThread 触发 qFatal）",
                len(left), names)
    logging.shutdown()
    os._exit(0)
