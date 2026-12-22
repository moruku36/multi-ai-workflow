import closed_record
import review_wake

_OK = frozenset(('rejected', 'duplicate', 'ignored', 'deferred', 'recorded', 'complete', 'disabled'))


class DurableWake:
    """Sole facade. Always boots CLOSED; one single-use lease per entry; sticky stop."""
    __slots__ = ('_p', '_b', '_cfg', '_env', '_deps', '_enabled', '_lease', '_busy', '_fresh')

    def __init__(self, p, b, config, environ, *, api, sources, lanes, preflight, now, enabled=False, fresh=None):
        self._fresh = fresh
        self._p, self._b, self._cfg, self._env = p, b, config, environ
        self._deps = {'api': api, 'sources': sources, 'lanes': lanes, 'preflight': preflight, 'now': now}
        self._enabled = enabled
        self._lease = None
        self._busy = False

    @property
    def stopped(self):
        return self._lease is None

    def poll(self):
        return self._run('P', 'poll')

    def receive(self, event):
        return self._run('H', 'receive', event)

    def _run(self, kind, name, *args):
        lease, self._lease = self._lease, None
        if lease is None or self._busy:
            return 'stopped'
        self._busy = True
        try:
            store = closed_record.guard(self._p, self._b, lease, kind)
            f2 = review_wake.LocalWake(store, self._cfg, self._env, enabled=self._enabled, **self._deps)
            f2.fresh = self._fresh
            r = getattr(f2, name)(*args)
            if type(r) is str and r in _OK and f2.stopped is False:
                self._lease = lease
                return r
        except BaseException:
            pass
        finally:
            self._busy = False
        return 'stopped'
