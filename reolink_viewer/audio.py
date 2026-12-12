"""Shared microphone talkback and mixed camera-audio playback.

Baichuan negotiation, ADPCM encoding and BcMedia framing follow the MIT
ha-reolink-talk reference implementation. Camera microphone audio is decoded
independently by FFmpeg and mixed into one non-blocking host output stream.
"""
from __future__ import annotations

import asyncio
import logging
import math
import queue
import shutil
import struct
import subprocess
import threading
import time
from urllib.parse import quote

import numpy as np
import sounddevice as sd


class UnsupportedTalkConfiguration(RuntimeError):
    """Camera talk settings cannot share the active microphone encoder."""


_AUDIO_METRICS_LOG = logging.getLogger("reolink_viewer.audio.metrics")


IMA_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
IMA_STEP = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31,
            34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
            130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371,
            408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166,
            1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024,
            3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845,
            8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500,
            20350, 22385, 24623, 27086, 29794, 32767]


def _ima_nibble(sample, predictor, index):
    step = IMA_STEP[index]
    diff = sample - predictor
    code = 8 if diff < 0 else 0
    diff = abs(diff)
    delta = step >> 3
    for bit, threshold in ((4, step), (2, step >> 1), (1, step >> 2)):
        if diff >= threshold:
            code |= bit
            diff -= threshold
            delta += threshold
    predictor = max(-32768, min(32767, predictor + (-delta if code & 8 else delta)))
    index = max(0, min(88, index + IMA_INDEX[code]))
    return code, predictor, index


class LiveAdpcmEncoder:
    """Incremental DVI-4 encoder with codec state retained across blocks."""
    def __init__(self, full_block_size):
        if full_block_size < 8:
            raise ValueError("ADPCM block size must be at least 8 bytes")
        self.full_block_size = full_block_size
        self.samples_per_block = (full_block_size - 4) * 2
        self.predictor = 0
        self.index = 0
        self.primed = False
        self.pending = []

    def feed(self, raw):
        raw = raw[:len(raw) & ~1]
        if raw:
            self.pending.extend(struct.unpack('<' + 'h' * (len(raw) // 2), raw))
        blocks = []
        if not self.primed and len(self.pending) >= self.samples_per_block + 1:
            self.predictor = self.pending.pop(0)
            self.primed = True
        while self.primed and len(self.pending) >= self.samples_per_block:
            samples = self.pending[:self.samples_per_block]
            del self.pending[:self.samples_per_block]
            block = bytearray(struct.pack('<hBB', self.predictor, self.index, 0))
            low_nibble = None
            for sample in samples:
                nibble, self.predictor, self.index = _ima_nibble(
                    sample, self.predictor, self.index
                )
                if low_nibble is None:
                    low_nibble = nibble
                else:
                    block.append(low_nibble | (nibble << 4))
                    low_nibble = None
            blocks.append(bytes(block))
        return blocks


def _bcmedia_packet(block):
    payload_len = len(block) + 4
    block_size = (len(block) - 4) // 2
    header = struct.pack('<IHHHH', 0x62773130, payload_len, payload_len,
                         0x0100, block_size)
    return header + block + b'\0' * ((-len(block)) % 8)


def _parse_talk_ability(xml):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    ability = root.find('.//TalkAbility')
    if ability is None:
        raise RuntimeError('TalkAbility was missing from the camera response')

    def text(path, default=''):
        element = ability.find(path)
        return (element.text or '').strip() if element is not None else default

    duplexes = [e.text.strip() for e in ability.findall('.//duplexList/duplex') if e.text]
    modes = [e.text.strip() for e in ability.findall('.//audioStreamModeList/audioStreamMode') if e.text]
    return {
        'duplex': 'FDX' if 'FDX' in duplexes else text('.//duplex', duplexes[0] if duplexes else 'FDX'),
        'mode': 'mixAudioStream' if 'mixAudioStream' in modes else text('.//audioStreamMode', modes[0] if modes else 'followVideoStream'),
        'type': text('.//audioConfig/audioType', 'adpcm'),
        'priority': text('.//audioConfig/priority'),
        'rate': int(text('.//audioConfig/sampleRate', '16000')),
        'precision': int(text('.//audioConfig/samplePrecision', '16')),
        'length': int(text('.//audioConfig/lengthPerEncoder', '1024')),
        'track': text('.//audioConfig/soundTrack', 'mono'),
    }


def _talk_config(channel, ability):
    priority = f"<priority>{ability['priority']}</priority>\n" if ability['priority'] else ''
    xml = (
        '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n'
        '<TalkConfig version="1.1">\n'
        f"<channelId>{channel}</channelId>\n<duplex>{ability['duplex']}</duplex>\n"
        f"<audioStreamMode>{ability['mode']}</audioStreamMode>\n<audioConfig>\n{priority}"
        f"<audioType>{ability['type']}</audioType>\n<sampleRate>{ability['rate']}</sampleRate>\n"
        f"<samplePrecision>{ability['precision']}</samplePrecision>\n"
        f"<lengthPerEncoder>{ability['length']}</lengthPerEncoder>\n"
        f"<soundTrack>{ability['track']}</soundTrack>\n</audioConfig>\n</TalkConfig>\n</body>\n"
    )
    talk_element = xml[xml.find('<TalkConfig'):xml.rfind('</TalkConfig>') + len('</TalkConfig>')] + '\n'
    return [xml, xml.split('\n', 1)[1], talk_element]


async def _send_binary(bc, channel, payload, enc_type):
    from reolink_aio.baichuan import util
    if not getattr(bc, '_logged_in', False):
        await bc.login()
    bc._mess_id = (getattr(bc, '_mess_id', 0) + 1) % 16777216
    ch_id = channel + 1
    ext = (
        '<?xml version="1.0" encoding="UTF-8" ?>\n'
        '<Extension version="1.1">\n<binaryData>1</binaryData>\n'
        f'<channelId>{channel}</channelId>\n</Extension>\n'
    )
    if enc_type == util.EncType.BC:
        encrypted_ext = util.encrypt_baichuan(ext, ch_id)
    else:
        encrypted_ext = bc._aes_encrypt(ext.encode('utf-8'))
    payload_offset = len(encrypted_ext)
    message_length = payload_offset + len(payload)
    header = (
        bytes.fromhex(util.HEADER_MAGIC) + (202).to_bytes(4, 'little')
        + message_length.to_bytes(4, 'little') + ch_id.to_bytes(1, 'little')
        + bc._mess_id.to_bytes(3, 'little') + bytes.fromhex('00001464')
        + payload_offset.to_bytes(4, 'little')
    )
    await bc._connect_if_needed()
    async with bc._login_mutex:
        bc._connection._transport.write(header + encrypted_ext + payload)


class _CameraAudioSource:
    """Reconnectable FFmpeg reader producing bounded PCM blocks."""
    def __init__(self, url, frame_bytes, queue_frames, sample_rate):
        self.url = url
        self.frame_bytes = int(frame_bytes)
        self.sample_rate = int(sample_rate)
        self.frames = queue.Queue(maxsize=int(queue_frames))
        self.stop_event = threading.Event()
        self.process = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self._metrics_lock = threading.Lock()
        self.frames_read = 0
        self.queue_drops = 0
        self.ffmpeg_restarts = 0
        self.read_failures = 0

    def start(self):
        self.thread.start()

    def _read_frame(self, stream):
        data = bytearray()
        while len(data) < self.frame_bytes and not self.stop_event.is_set():
            chunk = stream.read(self.frame_bytes - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data) if len(data) == self.frame_bytes else None

    def _run(self):
        ffmpeg = shutil.which('ffmpeg')
        while not self.stop_event.is_set():
            try:
                self.process = subprocess.Popen(
                    [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
                     '-rtsp_transport', 'tcp', '-i', self.url, '-vn', '-ac', '1',
                     '-ar', str(self.sample_rate), '-f', 's16le', 'pipe:1'],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                )
                with self._metrics_lock:
                    self.ffmpeg_restarts += 1
                while not self.stop_event.is_set() and self.process.poll() is None:
                    frame = self._read_frame(self.process.stdout)
                    if frame is None:
                        if not self.stop_event.is_set():
                            with self._metrics_lock:
                                self.read_failures += 1
                        break
                    try:
                        self.frames.put_nowait(frame)
                        with self._metrics_lock:
                            self.frames_read += 1
                    except queue.Full:
                        try:
                            self.frames.get_nowait()
                            self.frames.put_nowait(frame)
                            with self._metrics_lock:
                                self.frames_read += 1
                                self.queue_drops += 1
                        except queue.Empty:
                            pass
            except (OSError, ValueError):
                pass
            finally:
                proc, self.process = self.process, None
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            if not self.stop_event.wait(1.0):
                continue

    def stop(self):
        self.stop_event.set()
        proc = self.process
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def metrics_snapshot(self):
        with self._metrics_lock:
            return {
                "queued_frames": self.frames.qsize(),
                "frames_read": self.frames_read,
                "queue_drops": self.queue_drops,
                "ffmpeg_restarts": self.ffmpeg_restarts,
                "read_failures": self.read_failures,
            }


class CameraAudioMixer:
    """Mix independent camera queues into a single non-blocking output."""
    def __init__(self, cfg, nvr, username, password, stream='sub', master_volume=1.0,
                 channel_settings=None, sample_rate=16000, frame_ms=20,
                 source_buffer_ms=10000, mixed_buffer_ms=1000,
                 startup_buffer_ms=500, metrics_enabled=True,
                 metrics_interval_seconds=5):
        self.nvr = nvr
        self.username = username
        self.password = password
        self.rtsp_stream = stream
        self.master_volume = float(master_volume)
        self.channel_settings = channel_settings or {}
        self.sample_rate = int(sample_rate)
        self.frame_ms = max(1, int(frame_ms))
        self.frame_samples = max(1, round(self.sample_rate * self.frame_ms / 1000))
        self.frame_bytes = self.frame_samples * 2
        self.frame_seconds = self.frame_samples / self.sample_rate
        self.source_queue_frames = max(2, math.ceil(float(source_buffer_ms) / self.frame_ms))
        self.mixed_queue_frames = max(2, math.ceil(float(mixed_buffer_ms) / self.frame_ms))
        self.startup_frames = min(
            max(1, math.ceil(float(startup_buffer_ms) / self.frame_ms)),
            self.source_queue_frames,
            self.mixed_queue_frames,
        )
        self.metrics_enabled = bool(metrics_enabled)
        self.metrics_interval_seconds = max(1, int(metrics_interval_seconds))
        self.sources = {}
        self.source_primed = set()
        self.lock = threading.RLock()
        self.mixed = queue.Queue(maxsize=self.mixed_queue_frames)
        self.stop_event = threading.Event()
        self.mix_thread = None
        self.metrics_thread = None
        self.output_stream = None
        self.output_device = self._default_device('output')
        self.cfg = cfg
        self.source_starvation_frames = {}
        self.mixed_queue_drops = 0
        self.mixer_overruns = 0
        self.output_underflow_events = 0
        self.output_underflow_frames = 0
        self.output_device_underflows = 0
        self._output_started = False
        self._output_pending = bytearray()
        self._metrics_previous = {}
        self._metrics_previous_at = time.monotonic()
        if self.metrics_enabled:
            self._configure_metrics_logger()

    @staticmethod
    def _configure_metrics_logger():
        if not _AUDIO_METRICS_LOG.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            _AUDIO_METRICS_LOG.addHandler(handler)
        _AUDIO_METRICS_LOG.setLevel(logging.INFO)
        _AUDIO_METRICS_LOG.propagate = False

    @staticmethod
    def _default_device(direction):
        devices = sd.query_devices()
        default_input, default_output = sd.default.device
        channel_count = 'max_input_channels' if direction == 'input' else 'max_output_channels'
        listed = [(i, item) for i, item in enumerate(devices) if item[channel_count] > 0]
        named = next((i for i, item in listed
                      if str(item['name']).strip().casefold() == 'default'), None)
        if named is not None:
            return named
        return next((i for i, _ in listed if i == (default_input if direction == 'input' else default_output)),
                    listed[0][0] if listed else None)

    def _url(self, channel):
        user = quote(self.username, safe='')
        password = quote(self.password, safe='')
        port = int(self.nvr.get('rtsp_port', 554))
        number = channel['rtsp_channel']
        return (f"rtsp://{user}:{password}@{self.nvr['host']}:{port}/"
                f"Preview_{number:02d}_{self.rtsp_stream}")

    def is_enabled(self, channel_index):
        with self.lock:
            return channel_index in self.sources

    def set_enabled(self, channel, enabled):
        index = channel['index']
        with self.lock:
            if enabled and index in self.sources:
                return
            if not enabled and index not in self.sources:
                return
            if enabled:
                if not shutil.which('ffmpeg'):
                    raise RuntimeError('ffmpeg was not found; install FFmpeg to play camera audio.')
                if self.output_device is None:
                    raise RuntimeError('No default audio output device is available.')
                source = _CameraAudioSource(
                    self._url(channel), self.frame_bytes, self.source_queue_frames,
                    self.sample_rate,
                )
                self.sources[index] = (channel, source)
                self.source_primed.discard(index)
                self.source_starvation_frames[index] = 0
                self._metrics_previous.pop(index, None)
                if self.output_stream is None:
                    try:
                        self.stop_event.clear()
                        self._output_started = False
                        self.output_stream = sd.RawOutputStream(
                            samplerate=self.sample_rate, blocksize=self.frame_samples,
                            device=self.output_device,
                            channels=1, dtype='int16', callback=self._output_callback,
                        )
                        self.output_stream.start()
                        self.mix_thread = threading.Thread(target=self._mix_loop, daemon=True)
                        self.mix_thread.start()
                        if self.metrics_enabled:
                            self._metrics_previous_at = time.monotonic()
                            self.metrics_thread = threading.Thread(
                                target=self._metrics_loop, daemon=True
                            )
                            self.metrics_thread.start()
                    except Exception:
                        self.sources.pop(index, None)
                        self.output_stream = None
                        raise
                source.start()
            else:
                _channel, source = self.sources.pop(index)
                self.source_primed.discard(index)
                source.stop()
                if not self.sources:
                    self._stop_output_locked()

    def _volume(self, channel):
        setting = self.channel_settings.get(str(channel['rtsp_channel']), {})
        try:
            return max(0.0, float(setting.get('volume', 1.0)))
        except (AttributeError, TypeError, ValueError):
            return 1.0

    def _mix_loop(self):
        next_tick = time.monotonic()
        while not self.stop_event.is_set():
            with self.lock:
                active = list(self.sources.values())
            total = np.zeros(self.frame_samples, dtype=np.int32)
            for channel, source in active:
                index = channel['index']
                if index not in self.source_primed:
                    if source.frames.qsize() < self.startup_frames:
                        continue
                    self.source_primed.add(index)
                try:
                    frame = source.frames.get_nowait()
                except queue.Empty:
                    self.source_starvation_frames[index] = (
                        self.source_starvation_frames.get(index, 0) + 1
                    )
                    continue
                samples = np.frombuffer(frame, dtype='<i2').astype(np.int32)
                total += (samples * self._volume(channel)).astype(np.int32)
            mixed = np.clip(total * self.master_volume, -32768, 32767).astype('<i2').tobytes()
            try:
                self.mixed.put_nowait(mixed)
            except queue.Full:
                try:
                    self.mixed.get_nowait()
                    self.mixed.put_nowait(mixed)
                    self.mixed_queue_drops += 1
                except queue.Empty:
                    pass
            next_tick += self.frame_seconds
            now = time.monotonic()
            if now > next_tick:
                self.mixer_overruns += 1
                next_tick = now
            self.stop_event.wait(max(0, next_tick - now))

    def _output_callback(self, outdata, frames, timing, status):
        need = frames * 2
        pending = self._output_pending
        while len(pending) < need:
            try:
                pending.extend(self.mixed.get_nowait())
            except queue.Empty:
                break
        target_preroll = self.startup_frames * self.frame_bytes
        if (not self._output_started
                and len(pending) + self.mixed.qsize() * self.frame_bytes >= target_preroll):
            self._output_started = True
        if not self._output_started:
            outdata[:] = bytes(need)
            return
        chunk = pending[:need]
        del pending[:len(chunk)]
        missing = need - len(chunk)
        if missing:
            self.output_underflow_events += 1
            self.output_underflow_frames += missing // 2
        if getattr(status, "output_underflow", False):
            self.output_device_underflows += 1
        outdata[:] = bytes(chunk).ljust(need, b'\0')

    def _metrics_loop(self):
        while not self.stop_event.wait(self.metrics_interval_seconds):
            now = time.monotonic()
            elapsed = max(now - self._metrics_previous_at, 0.001)
            self._metrics_previous_at = now
            with self.lock:
                active = list(self.sources.items())
            per_camera = []
            for channel_index, (channel, source) in active:
                snapshot = source.metrics_snapshot()
                starvation = self.source_starvation_frames.get(channel_index, 0)
                previous = self._metrics_previous.get(channel_index, {})
                frames_read = snapshot['frames_read']
                queue_drops = snapshot['queue_drops']
                starvation_blocks = starvation
                starts = snapshot['ffmpeg_restarts']
                read_failures = snapshot['read_failures']
                read_fps = (frames_read - previous.get('frames_read', 0)) / elapsed
                dropped = queue_drops - previous.get('queue_drops', 0)
                starved_ms = (
                    starvation_blocks - previous.get('starvation_blocks', 0)
                ) * self.frame_ms
                starts_delta = starts - previous.get('ffmpeg_starts', 0)
                failures_delta = read_failures - previous.get('read_failures', 0)
                self._metrics_previous[channel_index] = {
                    'frames_read': frames_read,
                    'queue_drops': queue_drops,
                    'starvation_blocks': starvation_blocks,
                    'ffmpeg_starts': starts,
                    'read_failures': read_failures,
                }
                per_camera.append(
                    f"ch{channel['rtsp_channel']} q={snapshot['queued_frames']}/"
                    f"{self.source_queue_frames} read_fps={read_fps:.1f} "
                    f"dropped={dropped} starved_ms={starved_ms} "
                    f"ffmpeg_starts={starts_delta} read_failures={failures_delta}"
                )
            previous_mix_drops = getattr(self, '_metrics_previous_mix_drops', 0)
            previous_mix_overruns = getattr(self, '_metrics_previous_mix_overruns', 0)
            previous_output_events = getattr(self, '_metrics_previous_output_events', 0)
            previous_missing_frames = getattr(self, '_metrics_previous_missing_frames', 0)
            previous_device_underflows = getattr(self, '_metrics_previous_device_underflows', 0)
            mix_drops = self.mixed_queue_drops - previous_mix_drops
            mix_overruns = self.mixer_overruns - previous_mix_overruns
            output_events = self.output_underflow_events - previous_output_events
            missing_frames = self.output_underflow_frames - previous_missing_frames
            device_underflows = self.output_device_underflows - previous_device_underflows
            self._metrics_previous_mix_drops = self.mixed_queue_drops
            self._metrics_previous_mix_overruns = self.mixer_overruns
            self._metrics_previous_output_events = self.output_underflow_events
            self._metrics_previous_missing_frames = self.output_underflow_frames
            self._metrics_previous_device_underflows = self.output_device_underflows
            _AUDIO_METRICS_LOG.info(
                "camera-audio interval=%.1fs sources=%s mix_q=%s/%s mix_dropped=%s "
                "mix_overruns=%s output_underruns=%s missing_ms=%.1f "
                "device_underflows=%s",
                elapsed, "; ".join(per_camera) or "none",
                self.mixed.qsize(), self.mixed_queue_frames,
                mix_drops, mix_overruns, output_events,
                missing_frames * 1000 / self.sample_rate, device_underflows,
            )

    def _stop_output_locked(self):
        self.stop_event.set()
        if self.mix_thread and self.mix_thread.is_alive():
            self.mix_thread.join(timeout=1)
        self.mix_thread = None
        if self.metrics_thread and self.metrics_thread.is_alive():
            self.metrics_thread.join(timeout=1)
        self.metrics_thread = None
        if self.output_stream is not None:
            try:
                self.output_stream.stop()
                self.output_stream.close()
            except Exception:
                pass
            self.output_stream = None
        self._output_pending = bytearray()
        self._output_started = False
        while not self.mixed.empty():
            try:
                self.mixed.get_nowait()
            except queue.Empty:
                break

    def close(self):
        with self.lock:
            sources = [source for _channel, source in self.sources.values()]
            self.sources.clear()
            for source in sources:
                source.stop()
            self._stop_output_locked()


class TalkbackFanout:
    """One PC microphone capture feeding independent Baichuan sessions."""
    def __init__(self, nvr, username, password, input_rate=16000, blocksize=320,
                 status_callback=None):
        self.nvr = nvr
        self.username = username
        self.password = password
        self.input_rate = int(input_rate)
        self.blocksize = int(blocksize)
        self.input_device = CameraAudioMixer._default_device('input')
        self.status_callback = status_callback
        self.lock = threading.RLock()
        self.desired = set()
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._loop_main, daemon=True)
        self.thread.start()
        self.ready.wait()
        self.input_stream = None
        self.queues = {}
        self.tasks = {}
        self.encoder_profile = None
        self.encoder = None
        self.reported_errors = set()

    def _loop_main(self):
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()
        pending = asyncio.all_tasks(self.loop)
        for task in pending:
            task.cancel()
        if pending:
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        self.loop.close()

    def _capture(self, data, frames, timing, status):
        raw = bytes(data)
        self.loop.call_soon_threadsafe(self._broadcast, raw)

    def _broadcast(self, raw):
        if self.encoder is None or not self.queues:
            return
        for block in self.encoder.feed(raw):
            for audio_queue in list(self.queues.values()):
                if audio_queue.full():
                    try:
                        audio_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    audio_queue.put_nowait(block)
                except asyncio.QueueFull:
                    pass

    def set_enabled(self, channel_index, enabled):
        with self.lock:
            if enabled and channel_index in self.desired:
                return
            if not enabled and channel_index not in self.desired and self.desired:
                return
            if enabled:
                if self.input_device is None:
                    raise RuntimeError('No default audio input device is available.')
                if self.input_stream is None:
                    self.input_stream = sd.RawInputStream(
                        samplerate=self.input_rate, blocksize=self.blocksize,
                        device=self.input_device, channels=1, dtype='int16',
                        callback=self._capture,
                    )
                    self.input_stream.start()
                self.desired.add(channel_index)
                self.loop.call_soon_threadsafe(self._ensure_session, channel_index)
            else:
                self.desired.discard(channel_index)
                self.loop.call_soon_threadsafe(self._cancel_session, channel_index)
                if not self.desired and self.input_stream is not None:
                    try:
                        self.input_stream.stop()
                        self.input_stream.close()
                    except Exception:
                        pass
                    self.input_stream = None

    def is_enabled(self, channel_index):
        with self.lock:
            return channel_index in self.desired

    def _ensure_session(self, channel_index):
        if channel_index not in self.desired:
            return
        task = self.tasks.get(channel_index)
        if task is None or task.done():
            task = self.loop.create_task(self._session(channel_index))
            self.tasks[channel_index] = task

    def _cancel_session(self, channel_index):
        task = self.tasks.get(channel_index)
        if task is not None and not task.done():
            task.cancel()

    async def _session(self, channel_index):
        import aiohttp
        from reolink_aio.api import Host
        from reolink_aio.baichuan import util
        from reolink_aio.exceptions import ApiError

        session = None
        host = None
        enc_used = None
        try:
            session = aiohttp.ClientSession()
            host = Host(
                host=self.nvr['host'], username=self.username, password=self.password,
                port=self.nvr.get('http_port', 443), use_https=self.nvr.get('https', True),
                bc_port=self.nvr.get('baichuan_port', 9000),
                aiohttp_get_session_callback=lambda: session,
            )
            bc = host.baichuan
            await bc.login()
            ability = _parse_talk_ability(await bc.send(cmd_id=10, channel=channel_index))
            if ability['type'].lower() != 'adpcm':
                raise UnsupportedTalkConfiguration(
                    f"Camera talk codec {ability['type']} is unsupported; ADPCM is required."
                )
            if ability['rate'] != self.input_rate:
                raise UnsupportedTalkConfiguration(
                    f"Camera advertises {ability['rate']} Hz talk audio; shared microphone capture is {self.input_rate} Hz."
                )
            last_error = None
            for xml in _talk_config(channel_index, ability):
                for enc in (util.EncType.AES, util.EncType.BC):
                    try:
                        await bc.send(cmd_id=201, channel=channel_index, body=xml, enc_type=enc)
                        enc_used, last_error = enc, None
                        break
                    except ApiError as exc:
                        last_error = exc
                        if getattr(exc, 'rspCode', None) in (400, 421, 422):
                            try:
                                await bc.send(cmd_id=11, channel=channel_index, enc_type=enc)
                                await bc.send(cmd_id=201, channel=channel_index, body=xml, enc_type=enc)
                                enc_used, last_error = enc, None
                                break
                            except Exception:
                                pass
                        else:
                            raise
                if enc_used is not None:
                    break
            if enc_used is None:
                raise UnsupportedTalkConfiguration(f'Camera rejected TalkConfig: {last_error}')
            if not self._is_desired(channel_index):
                return
            profile = (ability['rate'], ability['length'], ability['type'].lower())
            if self.encoder_profile is not None and profile != self.encoder_profile:
                raise UnsupportedTalkConfiguration(
                    'This camera has a different talk audio format from another enabled camera; '
                    'disable the other Mic ON channel before enabling this one.'
                )
            if self.encoder_profile is None:
                self.encoder_profile = profile
                self.encoder = LiveAdpcmEncoder(ability['length'] // 2 + 4)
            audio_queue = asyncio.Queue(maxsize=8)
            self.queues[channel_index] = audio_queue
            while self._is_desired(channel_index):
                block = await audio_queue.get()
                await _send_binary(bc, channel_index, _bcmedia_packet(block), enc_used)
                audio_seconds = ((len(block) - 4) * 2 + 1) / ability['rate']
                await asyncio.sleep(audio_seconds)
        except asyncio.CancelledError:
            raise
        except UnsupportedTalkConfiguration as exc:
            with self.lock:
                self.desired.discard(channel_index)
            if self.status_callback:
                self.status_callback(channel_index, str(exc), True)
        except Exception as exc:
            if self.status_callback and channel_index not in self.reported_errors:
                self.reported_errors.add(channel_index)
                self.status_callback(channel_index, str(exc))
        finally:
            self.queues.pop(channel_index, None)
            if host is not None and enc_used is not None:
                try:
                    await host.baichuan.send(cmd_id=11, channel=channel_index, enc_type=enc_used)
                except Exception:
                    pass
            if host is not None:
                try:
                    await host.logout()
                except Exception:
                    pass
            if session is not None:
                await session.close()
            self.tasks.pop(channel_index, None)
            if not self._is_desired(channel_index):
                self.reported_errors.discard(channel_index)
            if not self.queues:
                self.encoder_profile = None
                self.encoder = None
            if self._is_desired(channel_index):
                # Recover a dropped/failed session while the user toggle stays on.
                await asyncio.sleep(1)
                self._ensure_session(channel_index)

    def _is_desired(self, channel_index):
        with self.lock:
            return channel_index in self.desired

    def clear_error(self, channel_index):
        self.reported_errors.discard(channel_index)

    def close(self):
        with self.lock:
            self.desired.clear()
            if self.input_stream is not None:
                try:
                    self.input_stream.stop()
                    self.input_stream.close()
                except Exception:
                    pass
                self.input_stream = None
        async def stop_all():
            tasks = list(self.tasks.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        future = asyncio.run_coroutine_threadsafe(stop_all(), self.loop)
        try:
            future.result(timeout=5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)


class AudioController:
    """Application-facing audio state and lifecycle coordinator."""
    def __init__(self, cfg, nvr, username, password, on_talk_error=None):
        audio = cfg.get('audio', {})
        metrics = audio.get('metrics', {}) or {}
        self.talk = TalkbackFanout(
            nvr, username, password,
            input_rate=audio.get('sample_rate', 16000),
            blocksize=audio.get('blocksize', 320),
            status_callback=on_talk_error,
        )
        self.mixer = CameraAudioMixer(
            cfg, nvr, username, password,
            stream=audio.get('stream', cfg.get('video', {}).get('stream', 'sub')),
            master_volume=audio.get('master_volume', 1.0),
            channel_settings=audio.get('channels', {}),
            sample_rate=audio.get('playback_sample_rate', 16000),
            frame_ms=audio.get('playback_frame_ms', 20),
            source_buffer_ms=audio.get('source_buffer_ms', 10000),
            mixed_buffer_ms=audio.get('mixed_buffer_ms', 1000),
            startup_buffer_ms=audio.get('startup_buffer_ms', 500),
            metrics_enabled=metrics.get('enabled', True),
            metrics_interval_seconds=metrics.get('interval_seconds', 5),
        )

    def talk_enabled(self, channel_index):
        return self.talk.is_enabled(channel_index)

    def speaker_enabled(self, channel_index):
        return self.mixer.is_enabled(channel_index)

    def set_talk(self, channel_index, enabled):
        if enabled:
            self.talk.clear_error(channel_index)
        self.talk.set_enabled(channel_index, enabled)

    def set_speaker(self, channel, enabled):
        self.mixer.set_enabled(channel, enabled)

    def close(self):
        self.talk.close()
        self.mixer.close()
