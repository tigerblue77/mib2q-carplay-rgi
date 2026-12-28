"""Record the state of the unit at every point where the power can go away.

Recording is on while <unit base>/cuts exists. A cut point is one numbered pickle of everything
below /mnt, with the files whose data was not followed by a sync yet. As a program this is the cp, mv, rm, mkdir, rmdir and sync of the unit:
record.py <unit base> <tool> <args>. It saves a cut point, and for cp a second one with
half of the copy written, then runs the real tool, or the one in <unit base>/rules.
"""
import os
import sys

TOOLS = ('cp', 'mv', 'rm', 'mkdir', 'rmdir', 'sync')


def cut(base, what):
    folder = base + '/cuts'
    if not os.path.isdir(folder):
        return
    import pickle
    mnt = base + '/mnt'
    state, unsaved = {}, []
    with open(base + '/synced', 'rb') as fp:
        synced = pickle.load(fp)
    for top, dirs, files in os.walk(mnt):
        for name in dirs:
            state[os.path.relpath(os.path.join(top, name), mnt)] = None
        for name in files:
            path = os.path.join(top, name)
            with open(path, 'rb') as fp:
                data = fp.read().replace(base.encode(), b'@UNIT@')
            state[os.path.relpath(path, mnt)] = (os.stat(path).st_mode & 0o777, data)
            if identity(path) not in synced:
                unsaved.append(os.path.relpath(path, mnt))
    with open('%s/%05d' % (folder, len(os.listdir(folder))), 'wb') as fp:
        pickle.dump((what.replace(base, ''), state, unsaved), fp)


def identity(path):
    # A rename keeps all three, so data that was never synced stays known under its new name.
    st = os.stat(path)
    return st.st_ino, st.st_mtime_ns, st.st_size


def saved(base):
    """Note that everything written so far is on disk."""
    import pickle
    done = {identity(os.path.join(top, name)) for top, _, files in os.walk(base + '/mnt') for name in files}
    with open(base + '/synced', 'wb') as fp:
        pickle.dump(done, fp)


def sync(base):
    cut(base, 'sync')
    if os.path.isdir(base + '/cuts'):
        saved(base)


def main():
    base, tool, args = sys.argv[1], sys.argv[2], sys.argv[3:]
    names = [a for a in args if not a.startswith('-')]
    what = ' '.join([tool] + names)
    if tool == 'sync':
        sync(base)
        return 0
    if any(n.startswith(base + '/mnt/') for n in names):
        cut(base, what)
        if tool == 'cp' and os.path.isfile(names[0]):
            with open(names[0], 'rb') as src, open(names[1], 'wb') as dst:
                data = src.read()
                dst.write(data[:len(data) // 2])
            cut(base, 'half ' + what)
    os.environ['PATH'] = base + '/rules:/bin:/usr/bin'
    os.execvp(tool, [tool] + args)


if __name__ == '__main__':
    sys.exit(main())
