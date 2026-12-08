#!/usr/bin/env python3
"""Exercise production unit dependencies with real systemd and inert processes.

Input is rendered by the Ansible test playbook. Only names, marker paths,
network/mount prerequisites and process commands are adapted for the isolated
user manager. This is not a Docker daemon, PXC, or production Ansible rollout test.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid


def main():
    if not __debug__:
        sys.exit("Run the regression without Python optimization; assertions are required")
    source = json.load(sys.stdin)
    prefix = 'tassadar-pxc-systemd-' + uuid.uuid4().hex[:12]
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    unit_dir = config / 'systemd/user'
    unit_dir.mkdir(parents=True, exist_ok=True)
    engine = prefix + '-docker.service'
    normal = prefix + '-pxc.service'
    bootstrap = prefix + '-bootstrap.service'
    target = prefix + '.target'
    names = [normal, bootstrap, engine, target]
    files = []
    directories = []
    checks = []
    error = None

    def ctl(*args, check=True):
        proc = subprocess.run(['systemctl', '--user', *args], capture_output=True,
                              text=True, timeout=30)
        if check and proc.returncode:
            raise RuntimeError('systemctl ' + ' '.join(args) + ': ' + proc.stderr.strip())
        return proc.stdout.strip()

    def prop(name, key):
        return ctl('show', name, '--property=' + key, '--value')

    def wait(name, state):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if prop(name, 'ActiveState') == state:
                return
            time.sleep(.05)
        raise AssertionError(name + ': expected ' + state + ', got ' + prop(name, 'ActiveState'))

    def pid(name):
        value = int(prop(name, 'MainPID'))
        assert value > 0, 'Expected a real running fixture process'
        return value

    def passed(name):
        checks.append(name)

    def write(path, content):
        assert not path.exists() and not path.is_symlink(), 'Refusing existing fixture path'
        path.write_text(content)
        files.append(path)

    def mkdir(path):
        assert not path.exists(), 'Refusing existing fixture directory'
        path.mkdir()
        directories.append(path)

    with tempfile.TemporaryDirectory(prefix=prefix + '-') as tmp:
        scratch = Path(tmp)
        ready = scratch / 'cluster-ready'
        authorized = scratch / 'bootstrap-authorized'

        def adapt(text):
            text = text.replace('pxc-bootstrap.service', bootstrap)
            text = text.replace('pxc.service', normal).replace('docker.service', engine)
            text = text.replace('multi-user.target', target)
            text = text.replace('/etc/tassadar/pxc/cluster-ready', str(ready))
            text = text.replace('/run/tassadar-pxc/bootstrap-authorized', str(authorized))
            text = re.sub(r'(?m)^Wants=network-online.target\n', '', text)
            text = text.replace('After=network-online.target ', 'After=')
            return re.sub(r'(?m)^RequiresMountsFor=.*\n', '', text)

        normal_text = adapt(source['normal'])
        bootstrap_text = adapt(source['bootstrap'])
        old_text = re.sub(r'(?m)^WantedBy=' + re.escape(engine) + r'\n', '', normal_text)
        engine_link = unit_dir / (engine + '.wants') / normal
        bootstrap_link = unit_dir / (engine + '.wants') / bootstrap
        override = ('[Service]\nType=simple\nExecStartPre=\nExecStart=\n'
                    'ExecStart=/bin/sleep infinity\nExecStop=\nExecStopPost=\n'
                    'TimeoutStopSec=5\n')
        try:
            write(unit_dir / engine, '[Unit]\nDescription=Isolated daemon process stub\n'
                  '[Service]\nType=simple\nExecStart=/bin/sleep infinity\n')
            write(unit_dir / target, '[Unit]\nDescription=Isolated install target\n')
            write(unit_dir / normal, old_text)
            write(unit_dir / bootstrap, bootstrap_text)
            for name in [normal, bootstrap]:
                dropin = unit_dir / (name + '.d')
                mkdir(dropin)
                write(dropin / 'test-process.conf', override)
            ctl('daemon-reload')
            for name in [engine, normal, bootstrap]:
                # Refuse any chance of executing production Docker or mount commands.
                command = prop(name, 'ExecStart')
                assert '/bin/sleep' in command and '/usr/bin/docker' not in command
                assert prop(name, 'ExecStartPre') == ''
                assert prop(name, 'ExecStopPost') == ''
            passed('fixtures-use-inert-processes-only')

            ready.touch()
            ctl('enable', normal)
            ctl('start', normal)
            wait(normal, 'active')
            ctl('stop', engine)
            wait(normal, 'inactive')
            ctl('start', engine)
            wait(engine, 'active')
            wait(normal, 'inactive')
            passed('requires-only-stop-start-reproduces-missing-pxc-start')

            (unit_dir / normal).write_text(normal_text)
            ctl('daemon-reload')
            assert ctl('is-enabled', normal) == 'enabled'
            assert not engine_link.exists()
            passed('enabled-status-does-not-refresh-new-install-links')

            ctl('reenable', normal)
            assert engine_link.is_symlink() and engine_link.resolve() == unit_dir / normal, 'Docker startup link was not created by reenable'
            wait(normal, 'inactive')
            ctl('start', normal)
            wait(normal, 'active')
            original = pid(normal)
            ctl('reenable', normal)
            assert pid(normal) == original
            passed('reenable-refreshes-links-without-starting-or-restarting-pxc')

            ctl('stop', engine)
            wait(normal, 'inactive')
            ctl('start', engine)
            wait(normal, 'active')
            passed('daemon-stop-start-pulls-normal-pxc')

            original = pid(normal)
            ctl('restart', engine)
            wait(normal, 'active')
            assert pid(normal) != original
            passed('daemon-restart-restarts-dependent-normal-pxc')

            ctl('stop', normal)
            wait(normal, 'inactive')
            time.sleep(.3)
            assert prop(engine, 'ActiveState') == 'active'
            assert prop(normal, 'ActiveState') == 'inactive'
            passed('explicit-maintenance-stop-stays-stopped')

            ctl('stop', engine)
            ready.unlink()
            ctl('start', engine)
            wait(engine, 'active')
            wait(normal, 'inactive')
            assert prop(normal, 'ConditionResult') == 'no'
            passed('no-cluster-ready-marker-prevents-normal-start')

            # Verify first deployment still works with a cold daemon and the new
            # daemon->normal Wants plus normal/bootstrap Conflicts relationship.
            ctl('stop', engine)
            authorized.touch()
            ctl('start', bootstrap)
            wait(engine, 'active')
            wait(bootstrap, 'active')
            assert prop(normal, 'ActiveState') == 'inactive'
            passed('explicit-fresh-bootstrap-works-with-cold-daemon')

            ctl('stop', engine)
            wait(bootstrap, 'inactive')
            ctl('start', engine)
            wait(engine, 'active')
            wait(bootstrap, 'inactive')
            assert not bootstrap_link.exists()
            assert prop(normal, 'ActiveState') == 'inactive'
            passed('daemon-start-never-restarts-interrupted-bootstrap')

            authorized.unlink()
            ready.touch()
            ctl('stop', engine)
            ctl('start', engine)
            wait(normal, 'active')
            assert prop(bootstrap, 'ActiveState') == 'inactive'
            passed('ready-cluster-starts-only-normal-unit')
        except Exception as exc:
            error = type(exc).__name__ + ': ' + str(exc)
        finally:
            ctl('stop', normal, bootstrap, engine, target, check=False)
            remaining_active = [name for name in [normal, bootstrap, engine]
                                if ctl('show', name, '--property=ActiveState', '--value', check=False)
                                in ['active', 'activating', 'deactivating']]
            if remaining_active:
                error = 'Fixture services did not stop: ' + ', '.join(remaining_active)
            ctl('disable', normal, bootstrap, check=False)
            for path in reversed(files):
                if path.exists() or path.is_symlink():
                    path.unlink()
            for parent in [unit_dir / (engine + '.wants'), unit_dir / (target + '.wants')]:
                for name in [normal, bootstrap]:
                    link = parent / name
                    if link.is_symlink():
                        link.unlink()
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            for path in reversed(directories):
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            ctl('daemon-reload')
            ctl('reset-failed', normal, bootstrap, engine, check=False)
            leftovers = list(unit_dir.glob(prefix + '*'))
            if leftovers:
                error = 'Fixture cleanup left unit paths: ' + ', '.join(p.name for p in leftovers)
            else:
                passed('all-owned-test-unit-files-and-links-removed')
    result = {'passed': len(checks), 'failed': int(error is not None), 'skipped': 0,
              'checks': checks,
              'scope': 'Real user systemd and rendered production dependencies; process, network and mount prerequisites are isolated fixtures. No real Docker/MySQL or VM rollout.'}
    if error:
        result['error'] = error
    print(json.dumps(result, indent=2))
    return int(error is not None)


if __name__ == '__main__':
    sys.exit(main())
