"""Standalone Reolink two-way audio diagnostic GUI.

Talk protocol and ADPCM/BcMedia framing are based on the MIT-licensed
ha-reolink-talk project (https://github.com/matthewholm/ha-reolink-talk),
which validated its framing against neolink. Uses reolink-aio for Baichuan
transport; ffmpeg and sounddevice handle RTSP playback and local audio I/O.
"""
from __future__ import annotations

import argparse
import asyncio
import queue
import shutil
import struct
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import quote

import sounddevice as sd

from reolink_viewer.config import load_config
from reolink_viewer.credentials import get_keepass_password
from reolink_viewer.reolink_api import ReolinkAPI


IMA_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
IMA_STEP = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31,
            34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
            130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371,
            408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166,
            1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024,
            3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845,
            8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500,
            20350, 22385, 24623, 27086, 29794, 32767]


def ima_nibble(sample, predictor, index):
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


class LiveEncoder:
    def __init__(self, block_size):
        self.block_size = block_size
        self.samples_per_block = (block_size - 4) * 2
        self.predictor = 0
        self.index = 0
        self.primed = False
        self.pending = []

    def feed(self, raw):
        raw = raw[:len(raw) & ~1]
        if raw:
            self.pending.extend(struct.unpack('<' + 'h' * (len(raw) // 2), raw))
        result = []
        if not self.primed and len(self.pending) >= self.samples_per_block + 1:
            self.predictor = self.pending.pop(0)
            self.primed = True
        while self.primed and len(self.pending) >= self.samples_per_block:
            samples, self.pending = self.pending[:self.samples_per_block], self.pending[self.samples_per_block:]
            block = bytearray(struct.pack('<hBB', self.predictor, self.index, 0))
            half = None
            for sample in samples:
                nib, self.predictor, self.index = ima_nibble(sample, self.predictor, self.index)
                if half is None:
                    half = nib
                else:
                    block.append(half | (nib << 4))
                    half = None
            result.append(bytes(block))
        return result


def bcmedia_packet(block):
    if len(block) < 5:
        return b''
    payload_len = len(block) + 4
    block_len = (len(block) - 4) // 2
    header = struct.pack('<IHHHH', 0x62773130, payload_len, payload_len, 0x0100, block_len)
    return header + block + b'\0' * ((-len(block)) % 8)


def parse_ability(xml):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    ta = root.find('.//TalkAbility')
    if ta is None:
        raise RuntimeError('TalkAbility is missing from camera response')
    def val(path, default):
        el = ta.find(path)
        return (el.text or '').strip() if el is not None else default
    duplexes = [e.text.strip() for e in ta.findall('.//duplexList/duplex') if e.text]
    modes = [e.text.strip() for e in ta.findall('.//audioStreamModeList/audioStreamMode') if e.text]
    return {
        'duplex': 'FDX' if 'FDX' in duplexes else val('.//duplex', duplexes[0] if duplexes else 'FDX'),
        'mode': 'mixAudioStream' if 'mixAudioStream' in modes else val('.//audioStreamMode', modes[0] if modes else 'followVideoStream'),
        'type': val('.//audioConfig/audioType', 'adpcm'),
        'priority': val('.//audioConfig/priority', ''),
        'rate': int(val('.//audioConfig/sampleRate', '16000')),
        'precision': int(val('.//audioConfig/samplePrecision', '16')),
        'length': int(val('.//audioConfig/lengthPerEncoder', '1024')),
        'track': val('.//audioConfig/soundTrack', 'mono'),
    }


def talk_config(channel, a):
    priority = f'<priority>{a["priority"]}</priority>\n' if a['priority'] else ''
    return ('<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n<TalkConfig version="1.1">\n'
            f'<channelId>{channel}</channelId>\n<duplex>{a["duplex"]}</duplex>\n'
            f'<audioStreamMode>{a["mode"]}</audioStreamMode>\n<audioConfig>\n{priority}'
            f'<audioType>{a["type"]}</audioType>\n<sampleRate>{a["rate"]}</sampleRate>\n'
            f'<samplePrecision>{a["precision"]}</samplePrecision>\n'
            f'<lengthPerEncoder>{a["length"]}</lengthPerEncoder>\n'
            f'<soundTrack>{a["track"]}</soundTrack>\n</audioConfig>\n</TalkConfig>\n</body>\n')


async def send_binary(bc, channel, payload, enc_type):
    from reolink_aio.baichuan import util
    if not getattr(bc, '_logged_in', False):
        await bc.login()
    bc._mess_id = (getattr(bc, '_mess_id', 0) + 1) % 16777216
    ch_id = channel + 1
    ext = ('<?xml version="1.0" encoding="UTF-8" ?>\n<Extension version="1.1">\n'
           '<binaryData>1</binaryData>\n' f'<channelId>{channel}</channelId>\n</Extension>\n')
    enc_ext = (util.encrypt_baichuan(ext, ch_id) if enc_type == util.EncType.BC
               else bc._aes_encrypt(ext.encode('utf-8')))
    offset = len(enc_ext)
    length = offset + len(payload)
    header = (bytes.fromhex(util.HEADER_MAGIC) + (202).to_bytes(4, 'little')
              + length.to_bytes(4, 'little') + ch_id.to_bytes(1, 'little')
              + bc._mess_id.to_bytes(3, 'little') + bytes.fromhex('00001464')
              + offset.to_bytes(4, 'little'))
    await bc._connect_if_needed()
    async with bc._login_mutex:
        bc._connection._transport.write(header + enc_ext + payload)


async def talk_session(host, channel, stop_event, pcm_queue, ready_callback):
    from reolink_aio.exceptions import ApiError
    from reolink_aio.baichuan import util
    bc = host.baichuan
    enc_used = None
    try:
        await bc.login()
        ability = parse_ability(await bc.send(cmd_id=10, channel=channel))
        if ability['type'].lower() != 'adpcm':
            raise RuntimeError(f"Camera talk codec is {ability['type']}; this diagnostic currently supports ADPCM")
        if ability['rate'] != 16000:
            raise RuntimeError(f"Camera advertises {ability['rate']} Hz talk audio; this diagnostic microphone path is configured for 16000 Hz")
        cfg = talk_config(channel, ability)
        last_error = None
        for candidate in (cfg, cfg.split('\n', 1)[1], cfg[cfg.find('<TalkConfig'):cfg.rfind('</TalkConfig>') + 13] + '\n'):
            for enc in (util.EncType.AES, util.EncType.BC):
                try:
                    await bc.send(cmd_id=201, channel=channel, body=candidate, enc_type=enc)
                    enc_used, last_error = enc, None
                    break
                except ApiError as exc:
                    last_error = exc
                    if getattr(exc, 'rspCode', None) in (400, 421, 422):
                        try:
                            await bc.send(cmd_id=11, channel=channel, enc_type=enc)
                            await bc.send(cmd_id=201, channel=channel, body=candidate, enc_type=enc)
                            enc_used, last_error = enc, None
                            break
                        except Exception:
                            pass
                    else:
                        raise
            if enc_used is not None:
                break
        if enc_used is None:
            raise RuntimeError(f'Camera rejected TalkConfig: {last_error}')
        full_block = ability['length'] // 2 + 4
        encoder = LiveEncoder(full_block)
        ready_callback(ability['rate'])
        while not stop_event.is_set():
            try:
                raw = await asyncio.to_thread(pcm_queue.get, True, 0.1)
            except queue.Empty:
                continue
            for block in encoder.feed(raw):
                packet = bcmedia_packet(block)
                await send_binary(bc, channel, packet, enc_used)
                await asyncio.sleep(max(0.001, (((len(block) - 4) * 2 + 1) / ability['rate'])))
    finally:
        if enc_used is not None:
            try:
                await bc.send(cmd_id=11, channel=channel, enc_type=enc_used)
            except Exception:
                pass


def rtsp_url(cfg, password, channel):
    nvr = cfg['nvr']
    port = int(nvr.get('rtsp_port', 554))
    user, pw = quote(nvr['username'], safe=''), quote(password, safe='')
    stream = cfg.get('video', {}).get('stream', 'sub')
    return f"rtsp://{user}:{pw}@{nvr['host']}:{port}/Preview_{channel['rtsp_channel']:02d}_{stream}"


class AudioDiagnostic(tk.Tk):
    def __init__(self, cfg, password, channels, nvr):
        super().__init__()
        self.cfg, self.password, self.channels, self.nvr = cfg, password, channels, nvr
        self.title('Reolink Two-Way Audio Diagnostic')
        self.geometry('480x230')
        self.stop_event = threading.Event()
        self.pcm_queue = queue.Queue(maxsize=30)
        self.input_stream = None
        self.talk_thread = None
        self.play_process = None
        self.play_thread = None
        self.play_stop = threading.Event()
        self.play_queue = queue.Queue(maxsize=24)
        labels = [f"{c['rtsp_channel']:02d} - {c['name']}" for c in channels]
        self.choice = ttk.Combobox(self, values=labels, state='readonly', width=42)
        preferred_channel = next(
            (i for i, channel in enumerate(channels) if channel['index'] == 7), 0
        )
        self.choice.current(preferred_channel)
        self.choice.pack(pady=(18, 8))
        devices = sd.query_devices()
        default_input, default_output = sd.default.device
        input_devices = [(i, d['name']) for i, d in enumerate(devices)
                         if d['max_input_channels'] > 0]
        output_devices = [(i, d['name']) for i, d in enumerate(devices)
                          if d['max_output_channels'] > 0]
        input_labels = [f"{i}: {name}" for i, name in input_devices]
        output_labels = [f"{i}: {name}" for i, name in output_devices]
        ttk.Label(self, text='Input device').pack(anchor='w', padx=20, pady=(2, 0))
        self.input_choice = ttk.Combobox(self, values=input_labels, state='readonly', width=55)
        self.input_choice.pack(pady=3)
        ttk.Label(self, text='Output device').pack(anchor='w', padx=20, pady=(2, 0))
        self.output_choice = ttk.Combobox(self, values=output_labels, state='readonly', width=55)
        self.output_choice.pack(pady=3)
        self._select_default_audio_device(self.input_choice, input_devices, default_input)
        self._select_default_audio_device(self.output_choice, output_devices, default_output)
        row = ttk.Frame(self)
        row.pack(pady=10)
        self.talk_btn = ttk.Button(row, text='Hold to Talk')
        self.talk_btn.pack(side='left', padx=5)
        self.talk_btn.bind('<ButtonPress-1>', self.start_talk)
        self.talk_btn.bind('<ButtonRelease-1>', self.stop_talk)
        self.play_btn = ttk.Button(row, text='Start Camera Audio', command=self.toggle_playback)
        self.play_btn.pack(side='left', padx=5)
        self.status = ttk.Label(self, text='Ready')
        self.status.pack(pady=2)
        self.protocol('WM_DELETE_WINDOW', self.close)

    def selected(self):
        return self.channels[self.choice.current()]

    @staticmethod
    def _select_default_audio_device(combo, devices, default_index):
        """Select the listed `default` entry, falling back to PortAudio's ID."""
        selected = next(
            (position for position, (_device_id, name) in enumerate(devices)
             if name.strip().casefold() == 'default'),
            None,
        )
        if selected is None:
            selected = next(
                (position for position, (device_id, _name) in enumerate(devices)
                 if device_id == default_index),
                0 if devices else None,
            )
        if selected is not None:
            combo.current(selected)

    @staticmethod
    def audio_device(combo):
        selection = combo.get()
        return int(selection.split(':', 1)[0]) if selection else None

    def input_callback(self, data, frames, timing, status):
        try:
            self.pcm_queue.put_nowait(bytes(data))
        except queue.Full:
            pass

    def start_talk(self, _event=None):
        if self.talk_thread and self.talk_thread.is_alive():
            return
        if self.input_choice.current() < 0:
            messagebox.showerror('Audio device', 'Select an input device first.')
            return
        self.stop_event.clear()
        while not self.pcm_queue.empty():
            try: self.pcm_queue.get_nowait()
            except queue.Empty: break
        channel = self.selected()['index']
        device = self.audio_device(self.input_choice)
        self.input_stream = sd.RawInputStream(samplerate=16000, blocksize=2048, device=device,
                                              channels=1, dtype='int16', callback=self.input_callback)
        self.input_stream.start()
        def run():
            try:
                asyncio.run(self._talk_with_host(channel))
            except Exception as exc:
                self.after(0, lambda e=exc: self.status.config(text=f'Talk error: {e}'))
            finally:
                self.after(0, lambda: self.status.config(text='Ready'))
        self.talk_thread = threading.Thread(target=run, daemon=True)
        self.talk_thread.start()
        self.status.config(text='Connecting…')

    async def _talk_with_host(self, channel):
        import aiohttp
        from reolink_aio.api import Host
        async with aiohttp.ClientSession() as session:
            host = Host(host=self.nvr['host'], username=self.nvr['username'], password=self.password,
                        port=self.nvr.get('http_port', 443), use_https=self.nvr.get('https', True),
                        bc_port=self.nvr.get('baichuan_port', 9000),
                        aiohttp_get_session_callback=lambda: session)
            try:
                await talk_session(host, channel, self.stop_event, self.pcm_queue,
                                   lambda rate: self.after(0, lambda: self.status.config(text=f'Talking at {rate} Hz')))
            finally:
                try:
                    await host.logout()
                except Exception:
                    pass

    def stop_talk(self, _event=None):
        self.stop_event.set()
        if self.input_stream:
            try: self.input_stream.stop(); self.input_stream.close()
            except Exception: pass
            self.input_stream = None
        self.status.config(text='Stopping talk…')

    def toggle_playback(self):
        if self.play_process and self.play_process.poll() is None:
            self.play_stop.set()
            self.play_process.terminate()
            self.play_btn.config(text='Start Camera Audio')
            return
        if not shutil.which('ffmpeg'):
            messagebox.showerror('FFmpeg required', 'Install ffmpeg to play the selected camera RTSP audio.')
            return
        if self.output_choice.current() < 0:
            messagebox.showerror('Audio device', 'Select an output device first.')
            return
        self.play_stop.clear()
        while not self.play_queue.empty():
            try: self.play_queue.get_nowait()
            except queue.Empty: break
        url = rtsp_url(self.cfg, self.password, self.selected())
        self.play_process = subprocess.Popen(
            [shutil.which('ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error', '-rtsp_transport', 'tcp',
             '-i', url, '-vn', '-ac', '1', '-ar', '16000', '-f', 's16le', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.play_btn.config(text='Stop Camera Audio')
        self.status.config(text='Connecting to camera audio…')
        device = self.audio_device(self.output_choice)
        self.play_thread = threading.Thread(target=self._play_worker, args=(device,), daemon=True)
        self.play_thread.start()

    def _play_worker(self, device):
        def reader():
            while not self.play_stop.is_set() and self.play_process and self.play_process.poll() is None:
                data = self.play_process.stdout.read(4096)
                if not data: break
                try: self.play_queue.put(data, timeout=0.5)
                except queue.Full: pass
        threading.Thread(target=reader, daemon=True).start()

        # Give FFmpeg/RTSP a little time to establish a steady stream before
        # opening the output device. 4096 bytes is 128 ms of mono 16 kHz PCM.
        preroll_chunks = 6
        while (not self.play_stop.is_set() and self.play_process
               and self.play_process.poll() is None
               and self.play_queue.qsize() < preroll_chunks):
            threading.Event().wait(0.02)

        pending = bytearray()

        def callback(outdata, frames, timing, status):
            need = frames * 2
            while len(pending) < need and not self.play_stop.is_set():
                try:
                    pending.extend(self.play_queue.get_nowait())
                except queue.Empty:
                    break
            # Keep any extra bytes for the next callback. Dropping this tail
            # discarded half of each FFmpeg chunk and made playback choppy.
            chunk = pending[:need]
            del pending[:len(chunk)]
            outdata[:] = bytes(chunk).ljust(need, b'\0')
        try:
            with sd.RawOutputStream(samplerate=16000, blocksize=1024, device=device,
                                    channels=1, dtype='int16', callback=callback):
                self.after(0, lambda: self.status.config(text='Camera audio playing'))
                while not self.play_stop.is_set() and self.play_process and self.play_process.poll() is None:
                    threading.Event().wait(0.1)
        except Exception as exc:
            self.after(0, lambda e=exc: self.status.config(text=f'Playback error: {e}'))
        finally:
            self.after(0, lambda: self.play_btn.config(text='Start Camera Audio'))

    def close(self):
        self.stop_talk()
        self.play_stop.set()
        if self.play_process and self.play_process.poll() is None:
            self.play_process.terminate()
        self.destroy()


def main():
    parser = argparse.ArgumentParser(description='Reolink two-way audio diagnostic GUI')
    parser.add_argument('--config', default='config.yaml', help='Use the viewer config file (default: config.yaml)')
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        nvr = cfg['nvr']
        print('Checking KeePass database; enter its master password in the terminal if prompted.', file=sys.stderr, flush=True)
        password = get_keepass_password(nvr['keepass_database'], nvr['keepass_entry'], nvr.get('keepass_group', ''))
        api = ReolinkAPI(nvr['host'], nvr.get('http_port', 443), nvr['username'], password,
                         https=nvr.get('https', True), verify_tls=nvr.get('verify_tls', False))
        channels = api.get_channels()
        if not channels:
            raise RuntimeError('NVR returned no channels.')
        try:
            import aiohttp  # noqa: F401
            from reolink_aio.api import Host  # noqa: F401
        except ImportError as exc:
            raise RuntimeError('Install reolink-aio and aiohttp to enable Baichuan talk audio.') from exc
        app = AudioDiagnostic(cfg, password, channels, nvr)
        app.mainloop()
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        try:
            root = tk.Tk(); root.withdraw(); messagebox.showerror('Reolink Audio Diagnostic', str(exc)); root.destroy()
        except Exception: pass
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
