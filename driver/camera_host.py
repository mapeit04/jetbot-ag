#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
camera_host.py - liest die CSI-Kamera des JetBots und reicht die Bilder an
                 jetbot_camera_node.py im Jazzy-Container weiter.

Laeuft auf dem Bot selbst (Host, Ubuntu 18.04), NICHT im Container:
Die CSI-Kamera braucht NVIDIA-Bibliotheken (Argus/GStreamer), die es nur
auf dem Jetson-System gibt. Die Bilder gehen ueber localhost (TCP) an den
ROS-Node im Container.

Start (per SSH auf dem Bot):
    python3 ~/jetbot_ros/camera_host.py
    python3 ~/jetbot_ros/camera_host.py --width 320 --height 240 --fps 15
    python3 ~/jetbot_ros/camera_host.py --flip 2     # Bild steht auf dem Kopf
    python3 ~/jetbot_ros/camera_host.py --test       # Testbild, ohne Kamera

Beenden mit Strg+C.
"""

import argparse
import socket
import struct
import sys
import time

import cv2
import numpy as np

MAGIC = b'JBC1'
# magic, Breite, Hoehe, Bytes Rohbild, Bytes JPEG, Zeitstempel
HEADER = struct.Struct('!4sIIIId')


def gst_pipeline(width, height, fps, flip):
    """GStreamer-Pipeline fuer die IMX219-CSI-Kamera am Jetson Nano.
    Aufnahme im 4:3-Modus 1640x1232, Verkleinern macht der Hardware-Konverter."""
    fps = max(1, min(30, int(fps)))
    return (
        'nvarguscamerasrc sensor-id=0 ! '
        'video/x-raw(memory:NVMM), width=1640, height=1232, format=NV12, framerate={fps}/1 ! '
        'nvvidconv flip-method={flip} ! '
        'video/x-raw, width={w}, height={h}, format=BGRx ! '
        'videoconvert ! video/x-raw, format=BGR ! '
        'appsink drop=true max-buffers=1 sync=false'
    ).format(fps=fps, flip=int(flip), w=int(width), h=int(height))


class TestPattern(object):
    """Bewegtes Testbild - zum Pruefen der Kette ohne Kamera."""

    def __init__(self, width, height, fps):
        self.w, self.h, self.dt = width, height, 1.0 / max(1, fps)

    def read(self):
        time.sleep(self.dt)
        img = np.full((self.h, self.w, 3), 40, np.uint8)
        x = int((time.time() * 120) % self.w)
        cv2.rectangle(img, (x, self.h // 4), (x + self.w // 8, 3 * self.h // 4),
                      (0, 200, 255), -1)
        cv2.putText(img, 'JetBot Testbild ' + time.strftime('%H:%M:%S'),
                    (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        return True, img

    def release(self):
        pass


def open_camera(args):
    if args.test:
        print('Testbild-Modus (keine Kamera)')
        return TestPattern(args.width, args.height, args.fps)
    pipeline = gst_pipeline(args.width, args.height, args.fps, args.flip)
    cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
    if not cap.isOpened():
        print('Kamera konnte nicht geoeffnet werden.')
        print('  - Benutzt ein anderes Programm die Kamera? (z. B. ein Notebook in JupyterLab)')
        print('  - Kabel der Kamera richtig herum eingesteckt?')
        print('  - Test ohne Kamera:  python3 camera_host.py --test')
        sys.exit(1)
    return cap


def main():
    p = argparse.ArgumentParser(description='JetBot-Kamera -> jetbot_camera_node.py')
    p.add_argument('--width', type=int, default=640)
    p.add_argument('--height', type=int, default=480)
    p.add_argument('--fps', type=int, default=15)
    p.add_argument('--quality', type=int, default=80, help='JPEG-Qualitaet 1-100')
    p.add_argument('--flip', type=int, default=0,
                   help='0 normal, 2 um 180 Grad gedreht, 4 horizontal gespiegelt, 6 vertikal')
    p.add_argument('--port', type=int, default=5555)
    p.add_argument('--test', action='store_true', help='Testbild statt Kamera')
    args = p.parse_args()

    cap = open_camera(args)
    print('Kamera offen: {}x{} @ {} fps'.format(args.width, args.height, args.fps))

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', args.port))
    srv.listen(1)

    try:
        while True:
            print('Warte auf jetbot_camera_node.py (Port {}) ...'.format(args.port))
            conn, _ = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            print('ROS-Node verbunden - sende Bilder')
            frames, t0 = 0, time.time()
            try:
                while True:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        print('Kein Bild von der Kamera - neuer Versuch')
                        time.sleep(0.2)
                        continue
                    frame = np.ascontiguousarray(frame)
                    ok, jpg = cv2.imencode('.jpg', frame,
                                           [int(cv2.IMWRITE_JPEG_QUALITY), args.quality])
                    if not ok:
                        continue
                    raw = frame.tobytes()
                    jpg = jpg.tobytes()
                    h, w = frame.shape[:2]
                    conn.sendall(HEADER.pack(MAGIC, w, h, len(raw), len(jpg), time.time()))
                    conn.sendall(raw)
                    conn.sendall(jpg)
                    frames += 1
                    if time.time() - t0 >= 10.0:
                        print('{:.1f} Bilder/s gesendet'.format(frames / (time.time() - t0)))
                        frames, t0 = 0, time.time()
            except (OSError, ConnectionError):
                print('ROS-Node getrennt')
            finally:
                conn.close()
    except KeyboardInterrupt:
        print('\nBeendet.')
    finally:
        cap.release()
        srv.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
