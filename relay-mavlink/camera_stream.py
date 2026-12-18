import collections
import collections.abc
import subprocess
import threading
import time
import urllib.parse


class CameraStream:
    def __init__(
        self,
        media_server_url,
        api_key,
        drone_id,
        camera_name="down",
        vehicle_name="Copter",
        frequency_hz=10,
    ):
        self.media_server_url = media_server_url.rstrip("/")
        self.api_key = api_key
        self.drone_id = drone_id
        self.camera_name = camera_name
        self.vehicle_name = vehicle_name
        self.frequency_hz = max(float(frequency_hz), 0.1)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None

    def start(self, drone_id):
        if drone_id != self.drone_id:
            print(f"[camera] Ignoring start request for unexpected drone {drone_id}")
            return

        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event = threading.Event()
            self._thread = threading.Thread(
                target=self._run,
                args=(self._stop_event,),
                name="camera-stream",
                daemon=True,
            )
            self._thread.start()

    def stop(self, drone_id):
        if drone_id == self.drone_id:
            self._stop_event.set()

    def _run(self, stop_event):
        try:
            import cv2
            import imageio_ffmpeg
            import numpy as np
        except ImportError as exc:
            print(f"[camera] Missing streaming dependency: {exc}")
            return

        try:
            if not hasattr(collections, "MutableMapping"):
                collections.MutableMapping = collections.abc.MutableMapping
            import airsim

            airsim_client = airsim.MultirotorClient()
            airsim_client.confirmConnection()
        except Exception as exc:
            print(f"[camera] Cannot connect to AirSim: {exc}")
            return

        encoded_key = urllib.parse.quote(self.api_key, safe="")
        stream_path = f"drone/{urllib.parse.quote(self.drone_id, safe='')}"
        publish_url = (
            f"{self.media_server_url.replace('://', f'://relay:{encoded_key}@', 1)}"
            f"/{stream_path}"
        )
        ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
        frame_interval = 1.0 / self.frequency_hz
        ffmpeg_process = None

        def start_publisher():
            command = [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "image2pipe",
                "-framerate",
                str(self.frequency_hz),
                "-vcodec",
                "mjpeg",
                "-i",
                "pipe:0",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-pix_fmt",
                "yuv420p",
                "-g",
                str(max(1, int(self.frequency_hz * 2))),
                "-f",
                "rtsp",
                "-rtsp_transport",
                "tcp",
                publish_url,
            ]
            return subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        print(f"[camera] Publishing AirSim {self.camera_name} to MediaMTX path {stream_path}")

        try:
            while not stop_event.is_set():
                started_at = time.monotonic()
                try:
                    if ffmpeg_process is None or ffmpeg_process.poll() is not None:
                        ffmpeg_process = start_publisher()
                        time.sleep(0.3)
                        if ffmpeg_process.poll() is not None:
                            print("[camera] FFmpeg publisher exited; check MediaMTX and libx264")
                            ffmpeg_process = None
                            stop_event.wait(2)
                            continue

                    images = airsim_client.simGetImages(
                        [
                            airsim.ImageRequest(
                                self.camera_name,
                                airsim.ImageType.Scene,
                                False,
                                True,
                            )
                        ],
                        vehicle_name=self.vehicle_name,
                    )
                    if not images or not images[0].image_data_uint8:
                        stop_event.wait(0.1)
                        continue

                    encoded_png = np.frombuffer(images[0].image_data_uint8, dtype=np.uint8)
                    image = cv2.imdecode(encoded_png, cv2.IMREAD_COLOR)
                    if image is None:
                        stop_event.wait(0.1)
                        continue

                    encoded, jpeg = cv2.imencode(
                        ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 80]
                    )
                    if encoded and ffmpeg_process.stdin:
                        ffmpeg_process.stdin.write(jpeg.tobytes())
                        ffmpeg_process.stdin.flush()
                except (BrokenPipeError, OSError) as exc:
                    print(f"[camera] MediaMTX publisher disconnected: {exc}")
                    if ffmpeg_process is not None:
                        ffmpeg_process.kill()
                        ffmpeg_process = None
                    stop_event.wait(1)
                except Exception as exc:
                    print(f"[camera] Frame capture failed: {exc}")
                    stop_event.wait(0.5)

                remaining = frame_interval - (time.monotonic() - started_at)
                if remaining > 0:
                    stop_event.wait(remaining)
        finally:
            if ffmpeg_process is not None and ffmpeg_process.poll() is None:
                ffmpeg_process.terminate()
                try:
                    ffmpeg_process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    ffmpeg_process.kill()
            print(f"[camera] MediaMTX publisher stopped for drone {self.drone_id}")