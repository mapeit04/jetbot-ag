#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
jetbot_camera_node.py - ROS2-Kamera-Node fuer den JetBot (Jazzy-Container)

Holt die Bilder von camera_host.py (laeuft auf dem Bot-Host, localhost) und
veroeffentlicht sie:
    /camera/image_raw              sensor_msgs/msg/Image (bgr8)
    /camera/image_raw/compressed   sensor_msgs/msg/CompressedImage (jpeg)

Gesendet wird nur, wenn jemand zuhoert. Ueber WLAN besser das komprimierte
Topic nehmen: das Rohbild ist etwa 20-mal groesser.

Empfangen und Senden laufen getrennt: Ist das WLAN langsam, wird immer das
neueste Bild verschickt und aeltere werden uebersprungen. So bremst ein
langsamer Zuhoerer die Kamera nicht aus.

Start (im Container, nachdem camera_host.py auf dem Host laeuft):
    source /jetbot/enable_jetbot.sh 42
    python3 /jetbot/jetbot_camera_node.py
    python3 /jetbot/jetbot_camera_node.py --ros-args -p topic:=/mein/bild

Parameter:
    topic     Basis-Topic                       (Standard: /camera/image_raw)
    frame_id  frame_id im Header (wie im URDF)  (Standard: camera_link)
    port      Port von camera_host.py           (Standard: 5555)
"""

import array
import os
import signal
import socket
import struct
import sys
import threading
import time

import rclpy
from rclpy.node import Node
from sensor_msgs.msg import CompressedImage, Image

try:
    from rclpy.executors import ExternalShutdownException
except ImportError:  # aeltere Distros
    class ExternalShutdownException(Exception):
        pass

MAGIC = b'JBC1'
HEADER = struct.Struct('!4sIIIId')


def recv_exact(sock, n):
    """Genau n Bytes lesen (TCP liefert Daten in beliebigen Stuecken)."""
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        k = sock.recv_into(view[got:], n - got)
        if k == 0:
            raise ConnectionError('camera_host.py hat die Verbindung beendet')
        got += k
    return buf


class JetbotCamera(Node):

    def __init__(self):
        super().__init__('jetbot_camera')
        self.declare_parameter('topic', '/camera/image_raw')
        self.declare_parameter('frame_id', 'camera_link')
        self.declare_parameter('port', 5555)

        topic = str(self.get_parameter('topic').value).rstrip('/')
        self.frame_id = str(self.get_parameter('frame_id').value)
        self.port = int(self.get_parameter('port').value)

        # Tiefe 1: Es zaehlt nur das neueste Bild, alte werden nicht nachgeschickt.
        self.pub_raw = self.create_publisher(Image, topic, 1)
        self.pub_jpg = self.create_publisher(CompressedImage, topic + '/compressed', 1)

        self.running = True
        self.cond = threading.Condition()
        self.latest = None      # (Breite, Hoehe, Rohbild, JPEG)
        self.seq = 0            # Nummer des neuesten Bilds
        self.received = 0
        self.published = 0
        self.t0 = time.monotonic()
        self.rx_thread = threading.Thread(target=self.receive_loop, daemon=True)
        self.tx_thread = threading.Thread(target=self.publish_loop, daemon=True)
        self.rx_thread.start()
        self.tx_thread.start()

        self.get_logger().info('Bereit. Sende auf {} und {}/compressed, hole Bilder von '
                               'localhost:{}'.format(topic, topic, self.port))

    # ------------------------------------------------------------------
    def receive_loop(self):
        last_wait_log = 0.0
        while self.running:
            try:
                sock = socket.create_connection(('127.0.0.1', self.port), timeout=2.0)
            except OSError:
                if time.monotonic() - last_wait_log > 5.0:
                    self.get_logger().info('Warte auf camera_host.py auf dem Bot-Host ...')
                    last_wait_log = time.monotonic()
                time.sleep(1.0)
                continue

            sock.settimeout(5.0)
            self.get_logger().info('Mit camera_host.py verbunden')
            try:
                while self.running:
                    magic, w, h, raw_len, jpg_len, _ = HEADER.unpack(
                        recv_exact(sock, HEADER.size))
                    if magic != MAGIC:
                        raise ValueError('unerwartete Daten von camera_host.py')
                    raw = recv_exact(sock, raw_len)
                    jpg = recv_exact(sock, jpg_len)
                    with self.cond:          # nur ablegen, Senden macht publish_loop
                        self.latest = (w, h, raw, jpg)
                        self.seq += 1
                        self.received += 1
                        self.cond.notify()
            except (OSError, ValueError) as e:
                if self.running:
                    self.get_logger().warning('Verbindung zu camera_host.py verloren: {}'.format(e))
            finally:
                sock.close()

    def publish_loop(self):
        last = 0
        while self.running:
            with self.cond:
                self.cond.wait_for(lambda: self.seq != last or not self.running, timeout=1.0)
                if not self.running or self.seq == last:
                    continue
                frame = self.latest
                last = self.seq
            self.publish(*frame)
            self.log_stats(frame[0], frame[1])

    def publish(self, w, h, raw, jpg):
        stamp = self.get_clock().now().to_msg()

        if self.pub_jpg.get_subscription_count() > 0:
            m = CompressedImage()
            m.header.stamp = stamp
            m.header.frame_id = self.frame_id
            m.format = 'jpeg'
            m.data = array.array('B', jpg)
            self.pub_jpg.publish(m)

        if self.pub_raw.get_subscription_count() > 0:
            m = Image()
            m.header.stamp = stamp
            m.header.frame_id = self.frame_id
            m.height = h
            m.width = w
            m.encoding = 'bgr8'
            m.is_bigendian = 0
            m.step = w * 3
            m.data = array.array('B', raw)
            self.pub_raw.publish(m)

        self.published += 1

    def log_stats(self, w, h):
        dt = time.monotonic() - self.t0
        if dt < 10.0:
            return
        with self.cond:
            received, self.received = self.received, 0
        published, self.published = self.published, 0
        self.t0 = time.monotonic()
        self.get_logger().info(
            '{:.1f} Bilder/s von der Kamera, {:.1f} Bilder/s gesendet ({}x{}), '
            'Zuhoerer: roh={} komprimiert={}'.format(
                received / dt, published / dt, w, h,
                self.pub_raw.get_subscription_count(),
                self.pub_jpg.get_subscription_count()))


def main():
    # Grosse Nachrichten im Hintergrund versenden lassen, statt publish() zu
    # blockieren, bis alles uebers WLAN ist (gilt fuer Fast DDS, Standard in Jazzy).
    os.environ.setdefault('RMW_FASTRTPS_PUBLICATION_MODE', 'ASYNCHRONOUS')
    rclpy.init(args=sys.argv)

    def _on_sigterm(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_sigterm)

    node = None
    try:
        node = JetbotCamera()
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.running = False
            with node.cond:
                node.cond.notify_all()
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == '__main__':
    sys.exit(main())
