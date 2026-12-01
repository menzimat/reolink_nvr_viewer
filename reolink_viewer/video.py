"""RTSP worker: OpenCV capture runs off the Tk main thread."""
import cv2
import threading
import time
from urllib.parse import quote

VALID_PROTOCOLS = {"rtsp", "rtmp", "http", "https", "onvif"}

class CameraStream:
    def __init__(self, channel, host, port, username, password, stream="sub",
                 reconnect_seconds=3, open_timeout=8, max_fps=15,
                 protocol="rtsp"):
        self.channel = channel
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.stream = stream
        self.protocol = str(protocol or "rtsp").lower()
        if self.protocol not in VALID_PROTOCOLS:
            raise ValueError(
                f"Unsupported streaming protocol {protocol!r}; choose from "
                f"{', '.join(sorted(VALID_PROTOCOLS))}."
            )
        self.reconnect_seconds = reconnect_seconds
        self.open_timeout = open_timeout
        self.max_fps = max_fps
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._frame = None
        self._status = "Starting"
        self._thread = None
        user = quote(username, safe="")
        password_q = quote(password, safe="")
        nvr_channel = channel["rtsp_channel"]
        if self.protocol == "rtmp":
            # Reolink multi-lens channel 9 requires lens-specific device
            # paths. Both available substreams use RTMP stream=1.
            if nvr_channel == 9:
                lens = "telephoto_sub" if stream == "main" else "sub"
                path = f"bcs/channel8_{lens}.bcs?channel=8&stream=1"
            else:
                path = f"bcs/channel{nvr_channel - 1}_sub.bcs?channel={nvr_channel - 1}&stream=0"
            self.url = (
                # Reolink's RTMP endpoint expects credentials as raw query
                # values; percent-encoding characters such as @ and $ makes
                # the NVR reject otherwise valid passwords.
                f"rtmp://{host}/{path}&user={username}&password={password}"
            )
        elif self.protocol == "onvif":
            try:
                from onvif import ONVIFCamera
            except ImportError as exc:
                raise RuntimeError("Install onvif-zeep to use ONVIF channels.") from exc
            camera = ONVIFCamera(host, 8000, username, password)
            media = camera.create_media_service()
            profiles = media.GetProfiles()
            if not profiles:
                raise RuntimeError(f"ONVIF returned no media profiles for channel {nvr_channel}.")
            wanted = "main" if stream == "main" else "sub"
            profile = next((p for p in profiles if wanted in str(getattr(p, "Name", "")).lower()), profiles[0])
            request = media.create_type("GetStreamUri")
            request.StreamSetup = {"Stream": "RTP-Unicast", "Transport": {"Protocol": "RTSP"}}
            request.ProfileToken = profile.token
            self.url = media.GetStreamUri(request).Uri
        else:
            default_port = {"rtsp": 554, "http": 80, "https": 443}[self.protocol]
            selected_port = self.port if self.protocol == "rtsp" else default_port
            port_suffix = f":{selected_port}" if selected_port != default_port else ""
            self.url = (
                f"{self.protocol}://{user}:{password_q}@{host}{port_suffix}/"
                f"Preview_{nvr_channel:02d}_{stream}"
            )

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"{self.protocol.upper()}-{self.channel['rtsp_channel']}",
            daemon=True
        )
        self._thread.start()

    def _set_status(self, value):
        with self._lock:
            self._status = value

    def _run(self):
        while not self._stop.is_set():
            cap = None
            try:
                self._set_status("Connecting")
                cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
                if not cap.isOpened():
                    self._set_status("Connection failed; retrying")
                    time.sleep(self.reconnect_seconds)
                    continue
                self._set_status("Live")
                delay = 1.0 / max(1, self.max_fps)
                while not self._stop.is_set():
                    started = time.monotonic()
                    ok, frame = cap.read()
                    if not ok:
                        self._set_status("Stream lost; reconnecting")
                        break
                    with self._lock:
                        self._frame = frame
                    remaining = delay - (time.monotonic() - started)
                    if remaining > 0:
                        self._stop.wait(remaining)
            except Exception as exc:
                self._set_status(f"Error: {exc}")
            finally:
                if cap is not None:
                    cap.release()
            if not self._stop.is_set():
                time.sleep(self.reconnect_seconds)
        self._set_status("Stopped")

    def get_frame(self):
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    @property
    def status(self):
        with self._lock:
            return self._status

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
