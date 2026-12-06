from io import BytesIO
from pathlib import Path
from shutil import which
from types import SimpleNamespace
from unittest.mock import Mock
import subprocess
import wave

import pytest

from spotified.api import DLContent, Episode, ParentStack, Query, Track
from spotified.config import Config, Spotified, LogHandler
from spotified.metadata import M3U8


class InputStream(BytesIO):
    def pos(self):
        return self.tell()


class Stream:
    def __init__(self, payload, advertised_size=None, skip=0):
        self.input = InputStream(payload)
        self.input.seek(skip)
        self.size = len(payload) if advertised_size is None else advertised_size

    def stream(self):
        return self.input


@pytest.fixture
def track(monkeypatch):
    monkeypatch.setattr('spotified.api.sleep', Mock())
    track = Track('track:test')
    track.name = 'Example'
    track.duration_ms = 1000
    return track


def test_partial_playlist_with_unknown_duration_keeps_later_entries(tmp_path):
    Config.Values.update(M3U8_LOCATION=str(tmp_path), M3U8_REL_PATHS=True)
    query = Query('interrupted')
    unknown = Track('track:unknown')
    short = Track('track:short')
    short.parse_metadata(None, {'duration_ms': 0})
    saved = Track('track:saved')
    saved.duration_ms = 2459
    paths = [None, None, tmp_path / 'short.ogg', tmp_path / 'saved.ogg']
    playlist = M3U8(paths, Track, query)
    playlist.write([None, unknown, short, saved], paths)

    entries = Path(playlist.path).read_text().splitlines()
    assert f'#EXTINF:-1, {unknown}' in entries
    assert f'#EXTINF:0, {short}' in entries
    assert f'#EXTINF:2, {saved}' in entries
    assert entries.count('# None') == 2
    assert 'short.ogg' in entries and 'saved.ogg' in entries


def test_download_queue_accepts_mixed_known_and_unknown_durations(track, monkeypatch):
    Config.Values['OPTIMIZED_DOWNLOADING'] = True
    query = Query('mixed')
    unknown = Track('track:unknown')
    query.requested_objs = [[unknown, track]]
    monkeypatch.setattr(ParentStack, 'check_skippable', lambda self: False)
    monkeypatch.setattr(Config, 'test_mode', lambda: True)
    query.download()
    assert set(query.recurse_DLC()) == {track, unknown}


@pytest.mark.parametrize('duration,length', [(None, None), (0, '0:00'), (65000, '1:05')])
def test_optional_lyrics_length(track, tmp_path, monkeypatch, duration, length):
    Config.Values.update(LYRICS_TO_FILE=True, LYRICS_MD_HEADER=True, LYRICS_LOCATION=str(tmp_path))
    track.duration_ms = duration
    track.album = SimpleNamespace(name='Album')
    monkeypatch.setattr(track, 'output_path', lambda *args: tmp_path / 'example.ogg')
    monkeypatch.setattr(Spotified, 'invoke_url', lambda *args, **kwargs: {
        'lyrics': {'syncType': 'UNSYNCED', 'lines': [{'words': 'Example line'}]}})
    track.fetch_lyrics(ParentStack([track]))
    lines = (tmp_path / 'example.lrc').read_text().splitlines()
    assert 'Example line' in lines
    assert [line for line in lines if line.startswith('[length:')] == ([f'[length: {length}]'] if length else [])


def test_incomplete_stream_restarts_from_fresh_source(track, tmp_path, monkeypatch):
    original = Stream(b'partial', advertised_size=20)
    replacement = Stream(b'header-complete', skip=7)
    reconnect = Mock()
    fetch = Mock(return_value=replacement)
    monkeypatch.setattr(Spotified, 'reconnect', reconnect)
    monkeypatch.setattr(track, 'fetch_stream', fetch)
    path = tmp_path / 'audio.tmp'
    assert track.fetch_stream_content(original, path, SimpleNamespace(PBARS=[])) is not None
    assert path.read_bytes() == b'complete'
    reconnect.assert_called_once()
    fetch.assert_called_once()
    assert original.input.closed and replacement.input.closed


def test_truncated_stream_is_removed(track, tmp_path):
    Config.Values['RETRY_ATTEMPTS'] = 0
    path = tmp_path / 'audio.tmp'
    stream = Stream(b'partial', advertised_size=20)
    assert track.fetch_stream_content(stream, path, SimpleNamespace(PBARS=[])) is None
    assert not path.exists()
    assert stream.input.closed


def test_interrupt_does_not_retry_and_removes_partial(track, tmp_path, monkeypatch):
    stream = Stream(b'audio')
    stream.input.read = Mock(side_effect=KeyboardInterrupt)
    fetch = Mock()
    monkeypatch.setattr(track, 'fetch_stream', fetch)
    path = tmp_path / 'audio.tmp'
    with pytest.raises(KeyboardInterrupt):
        track.fetch_stream_content(stream, path, SimpleNamespace(PBARS=[]))
    assert not path.exists()
    assert stream.input.closed
    fetch.assert_not_called()


@pytest.mark.parametrize('delay', [0.5, 1, 2, 5, 6, 30])
def test_wait_respects_small_delays(track, delay):
    from spotified.api import sleep
    Config.Values['BULK_WAIT_TIME'] = delay
    track.wait_between_downloads()
    sleep.assert_called_once_with(delay)


class StreamingResponse:
    status_code = 200
    headers = {'Content-Length': '10'}
    closed = False

    @property
    def content(self):
        raise AssertionError('Stream response must not be buffered with .content')

    def iter_content(self, chunk_size):
        yield b'first'
        yield b'last!'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


def test_direct_episode_streams_and_closes_response(tmp_path, monkeypatch):
    episode = Episode('episode:test')
    monkeypatch.setattr(episode, 'set_dl_status', Mock())
    response = StreamingResponse()
    monkeypatch.setattr(Spotified, 'get_request', Mock(return_value=response))
    path = tmp_path / 'podcasts' / 'episode.tmp'
    assert episode.download_directly(path) is not None
    assert path.read_bytes() == b'firstlast!'
    assert response.closed


def test_direct_episode_truncation_is_removed(tmp_path, monkeypatch):
    episode = Episode('episode:test')
    monkeypatch.setattr(episode, 'set_dl_status', Mock())
    response = StreamingResponse()
    response.headers = {'Content-Length': '100'}
    monkeypatch.setattr(Spotified, 'get_request', Mock(return_value=response))
    path = tmp_path / 'episode.tmp'
    with pytest.raises(IOError, match='Incomplete'):
        episode.download_directly(path)
    assert not path.exists()
    assert response.closed


def test_cleanup_only_removes_owned_temporaries(tmp_path, monkeypatch):
    source = tmp_path / 'music' / 'song.ogg'
    source.parent.mkdir()
    unrelated = source.with_suffix('.tmp')
    unrelated.write_bytes(b'keep me')
    own = DLContent.temporary_download_path(source)
    own.write_bytes(b'partial')
    assert own != unrelated
    monkeypatch.setattr(LogHandler, 'kill_logger', Mock())
    Spotified.end()
    assert not own.exists()
    assert unrelated.read_bytes() == b'keep me'


@pytest.mark.skipif(not which('ffmpeg') or not which('ffprobe'), reason='FFmpeg is not installed')
def test_real_ffmpeg_conversion_is_atomic_and_handles_spaces(tmp_path):
    source = tmp_path / 'input file.wav'
    destination = tmp_path / 'output file.mp3'
    with wave.open(str(source), 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b'\x00\x00' * 800)
    destination.write_bytes(b'previous output')
    with pytest.raises(Exception):
        DLContent.run_ffm(source, None, destination, ['-c:a', 'invalid-test-codec'])
    assert source.is_file()
    assert destination.read_bytes() == b'previous output'
    assert not list(tmp_path.glob('.spotified_*'))
    DLContent.run_ffm(source, None, destination, ['-c:a', 'libmp3lame'])
    assert not source.exists()
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name',
                            '-of', 'csv=p=0', str(destination)], text=True, capture_output=True, check=True)
    assert probe.stdout.strip() == 'mp3'
    assert not list(tmp_path.glob('.spotified_*'))
