import errno
import filecmp
import ftplib
import io
from pathlib import Path
from unittest import mock

import pytest

CONTENT = bytes(range(256)) * 400


@pytest.fixture
def no_size(monkeypatch):
    """Let the server not know the SIZE command."""

    def size(self, filename):
        raise ftplib.error_perm('500 Command "SIZE" not understood.')

    monkeypatch.setattr(ftplib.FTP, 'size', size)


@pytest.fixture
def interrupt(monkeypatch):
    """Interrupt the given number of downloads after the first block."""
    monkeypatch.setattr('flexget.components.ftp.ftp_download.time', mock.Mock())
    retrbinary = ftplib.FTP.retrbinary
    remaining = 0

    def interrupted_retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        nonlocal remaining
        if not remaining:
            return retrbinary(self, cmd, callback, blocksize, rest)
        remaining -= 1

        def write_and_fail(data):
            callback(data)
            raise EOFError

        return retrbinary(self, cmd, write_and_fail, 1000, rest)

    def interrupt(times):
        nonlocal remaining
        remaining = times

    monkeypatch.setattr(ftplib.FTP, 'retrbinary', interrupted_retrbinary)
    return interrupt


@pytest.fixture
def refuse(monkeypatch):
    """Let the server refuse the download of a file."""
    monkeypatch.setattr('flexget.components.ftp.ftp_download.time', mock.Mock())
    retrbinary = ftplib.FTP.retrbinary

    def refuse(file_name):
        def refusing_retrbinary(self, cmd, *args, **kwargs):
            if cmd == f'RETR {file_name}':
                raise ftplib.error_perm('550 Permission denied.')
            return retrbinary(self, cmd, *args, **kwargs)

        monkeypatch.setattr(ftplib.FTP, 'retrbinary', refusing_retrbinary)

    return refuse


@pytest.fixture
def full_disk(monkeypatch):
    """Let the given number of downloads fail when the buffered data is written to the disk."""
    monkeypatch.setattr('flexget.components.ftp.ftp_download.time', mock.Mock())
    path_open = Path.open
    remaining = 0

    class FullDisk(io.FileIO):
        def write(self, data):
            raise OSError(errno.ENOSPC, 'No space left on device')

    def open_file(self, mode='r', *args, **kwargs):
        nonlocal remaining
        if not remaining or mode != 'a+b':
            return path_open(self, mode, *args, **kwargs)
        remaining -= 1
        return io.BufferedRandom(FullDisk(self, 'a+'), buffer_size=2 * len(CONTENT))

    def full_disk(times):
        nonlocal remaining
        remaining = times

    monkeypatch.setattr(Path, 'open', open_file)
    return full_disk


@pytest.mark.require_optional_deps
@pytest.mark.xdist_group(name='ftp')
class TestFtpDownload:
    config = """
        templates:
          global:
            mock:
              - { title: file_to_download, url: to_be_populated }
            accept_all: yes
            max_reruns: 0
        tasks:
          keep_origin:
            ftp_download:
              delete_origin: False
              ftp_tmp_path: __tmp__
              use-ssl: False
          delete_origin:
            ftp_download:
              delete_origin: True
              ftp_tmp_path: __tmp__
              use-ssl: False
          use_ssl:
            ftp_download:
              delete_origin: False
              ftp_tmp_path: __tmp__
              use-ssl: True
        """

    def test_keep_origin(self, execute_task, tmp_path, manager, ftpserver):
        ftpserver.reset_tmp_dirs()
        manager.config['templates']['global']['mock'][0]['url'] = ftpserver.put_files(
            'a.txt', style='url', anon=False
        )[0]
        execute_task('keep_origin')
        assert filecmp.cmp(Path(__file__).parent / 'a.txt', tmp_path / 'a.txt')
        assert list(ftpserver.get_file_paths(style='rel_path', anon=False)) == ['a.txt']

    def test_delete_origin(self, execute_task, tmp_path, manager, ftpserver):
        ftpserver.reset_tmp_dirs()
        manager.config['templates']['global']['mock'][0]['url'] = ftpserver.put_files(
            'a.txt', style='url', anon=False
        )[0]
        execute_task('delete_origin')
        assert filecmp.cmp(Path(__file__).parent / 'a.txt', tmp_path / 'a.txt')
        assert list(ftpserver.get_file_paths(style='rel_path', anon=False)) == []

    @pytest.fixture
    def origin(self, manager, ftpserver, tmp_path_factory):
        """Put `CONTENT` on the server as `file.bin` and return a function that lists the files left there."""
        ftpserver.reset_tmp_dirs()
        source = tmp_path_factory.mktemp('source') / 'file.bin'
        source.write_bytes(CONTENT)
        manager.config['templates']['global']['mock'][0]['url'] = ftpserver.put_files(
            str(source), style='url', anon=False
        )[0]
        return lambda: list(ftpserver.get_file_paths(style='rel_path', anon=False))

    def test_resume(self, execute_task, tmp_path, origin, interrupt):
        interrupt(times=3)
        task = execute_task('delete_origin')
        assert (tmp_path / 'file.bin').read_bytes() == CONTENT
        assert task.accepted
        assert origin() == []

    @pytest.mark.usefixtures('no_size')
    def test_resume_unknown_size(self, execute_task, tmp_path, origin, interrupt):
        interrupt(times=3)
        task = execute_task('delete_origin')
        assert (tmp_path / 'file.bin').read_bytes() == CONTENT
        assert task.accepted
        assert origin() == []

    def test_resume_existing_file(self, execute_task, tmp_path, origin):
        (tmp_path / 'file.bin').write_bytes(CONTENT[:5000])
        execute_task('delete_origin')
        assert (tmp_path / 'file.bin').read_bytes() == CONTENT
        assert origin() == []

    def test_existing_file_larger_than_origin(self, execute_task, tmp_path, origin):
        (tmp_path / 'file.bin').write_bytes(CONTENT + b'more')
        task = execute_task('delete_origin')
        assert task.failed
        assert origin() == ['file.bin']

    def test_disk_full_for_a_moment(self, execute_task, tmp_path, origin, full_disk):
        full_disk(times=1)
        task = execute_task('delete_origin')
        assert (tmp_path / 'file.bin').read_bytes() == CONTENT
        assert task.accepted
        assert origin() == []

    def test_disk_full_keeps_origin(self, execute_task, origin, full_disk):
        full_disk(times=100)
        task = execute_task('delete_origin')
        assert task.failed
        assert origin() == ['file.bin']

    def test_control_connection_closed(self, execute_task, tmp_path, origin, monkeypatch):
        voidcmd = ftplib.FTP.voidcmd
        closed = iter([True] * 3)

        def closed_voidcmd(self, cmd):
            if cmd == 'NOOP' and next(closed, False):
                raise EOFError
            return voidcmd(self, cmd)

        monkeypatch.setattr(ftplib.FTP, 'voidcmd', closed_voidcmd)
        execute_task('delete_origin')
        assert (tmp_path / 'file.bin').read_bytes() == CONTENT
        assert origin() == []

    def test_refused_download_keeps_origin(self, execute_task, origin, refuse):
        refuse('file.bin')
        task = execute_task('delete_origin')
        assert task.failed
        assert origin() == ['file.bin']

    @pytest.mark.usefixtures('no_size')
    def test_refused_download_unknown_size_keeps_origin(self, execute_task, origin, refuse):
        refuse('file.bin')
        task = execute_task('delete_origin')
        assert task.failed
        assert origin() == ['file.bin']

    def test_refused_download_in_folder(self, execute_task, tmp_path, manager, ftpserver, refuse):
        ftpserver.reset_tmp_dirs()
        source = str(Path(__file__).parent / 'a.txt')
        url = ftpserver.put_files(
            [{'src': source, 'dest': f'show/{name}'} for name in ('a.txt', 'b.txt', 'sub/c.txt')],
            style='url',
            anon=False,
        )[0]
        manager.config['templates']['global']['mock'][0]['url'] = url.rsplit('/', 1)[0]
        refuse('c.txt')
        task = execute_task('delete_origin')
        assert task.failed
        assert filecmp.cmp(source, tmp_path / 'show' / 'a.txt')
        assert filecmp.cmp(source, tmp_path / 'show' / 'b.txt')
        assert list(ftpserver.get_file_paths(style='rel_path', anon=False)) == ['show/sub/c.txt']

    def test_use_ssl(self, execute_task, tmp_path, manager, ftpserver_TLS):  # noqa: N803
        ftpserver_TLS.reset_tmp_dirs()
        manager.config['templates']['global']['mock'][0]['url'] = ftpserver_TLS.put_files(
            'a.txt', style='url', anon=False
        )[0]
        execute_task('use_ssl')
        assert filecmp.cmp(Path(__file__).parent / 'a.txt', tmp_path / 'a.txt')
        assert list(ftpserver_TLS.get_file_paths(style='rel_path', anon=False)) == ['a.txt']
