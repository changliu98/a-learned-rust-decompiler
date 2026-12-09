"""Lightweight request coordinators, with no whole-evaluation admission cap.

Heavy work is admitted by the shared function queue. These threads await its
futures or serve small RPCs; a waiting evaluation cannot block another RPC.
"""
from concurrent.futures import Future
import threading


class RequestThreads:
    def __init__(self, name):
        self.name = name
        self._threads = set()
        self._lock = threading.Lock()
        self._closing = False

    def submit(self, function, *args):
        future = Future()

        def run():
            try:
                if future.set_running_or_notify_cancel():
                    future.set_result(function(*args))
            except BaseException as error:
                future.set_exception(error)
            finally:
                with self._lock:
                    self._threads.discard(threading.current_thread())

        with self._lock:
            if self._closing:
                raise RuntimeError('request service is closing')
            thread = threading.Thread(target=run, name=self.name, daemon=True)
            self._threads.add(thread)
            thread.start()
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._lock:
            self._closing = True
            threads = tuple(self._threads)
        if wait:
            for thread in threads:
                thread.join()

    def live(self):
        with self._lock:
            return any(thread.is_alive() for thread in self._threads)
