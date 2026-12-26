"""Small v1 runtime query shared by Settings and sessionctl."""
from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeStatus:
    remote_enabled: bool
    locker_retry_available: bool

    @classmethod
    def decode(cls, reply, epoch, command):
        """Only an explicit rejection by an older core allows a metrics retry."""
        if reply.get('event') != 'reply' or not epoch or reply.get('epoch') != epoch:
            raise ValueError('Invalid runtime status epoch')
        if reply.get('status') != 'accepted':
            if (command == 'runtime_status' and reply.get('status') == 'rejected'
                    and reply.get('reason') == 'unsupported_command'):
                return None
            raise ValueError('Runtime status request rejected')
        remote = reply.get('remote_input')
        # A core predating explicit locker recovery may still serve Settings.
        retry = reply.get('locker_retry_available', False if command == 'metrics' else None)
        if not isinstance(remote, dict) or type(remote.get('enabled')) is not bool or type(retry) is not bool:
            raise ValueError('Invalid runtime status')
        return cls(remote['enabled'], retry)

    @classmethod
    def read(cls, control):
        status = cls.decode(control.request('runtime_status'), control.epoch, 'runtime_status')
        if status is None:
            status = cls.decode(control.request('metrics'), control.epoch, 'metrics')
        return status
