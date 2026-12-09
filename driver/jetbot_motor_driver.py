#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
jetbot_motor_driver.py - ROS2-Motor-Treiber fuer den echten (Waveshare-)JetBot

Geschrieben fuer Jazzy, laeuft aber genauso unter Foxy (und Humble):
  - nur rclpy-Funktionen, die es in allen diesen Versionen gibt
  - Python-3.6-kompatibel (Jetson Nano / JetPack 4.x)
  - keine Zusatzpakete noetig (I2C direkt ueber /dev/i2c-*)

Abonniert:   /cmd_vel   (geometry_msgs/msg/Twist, optional TwistStamped)
Rechnet:     Differentialantrieb  v, omega  ->  linkes / rechtes Rad
Sicherheit:  Watchdog stoppt die Motoren, wenn laenger als `cmd_timeout`
             kein Befehl kommt (z. B. WLAN weg, Teleop beendet)

------------------------------------------------------------------------------
1) Hardware-Test OHNE ROS  (Raeder in die Luft!)
       python3 jetbot_motor_driver.py --selftest
       python3 jetbot_motor_driver.py --selftest --backend direct
       python3 jetbot_motor_driver.py --selftest --invert-left --swap

2) ROS2-Node auf dem JetBot starten
       source /opt/ros/foxy/setup.bash
       python3 jetbot_motor_driver.py
       python3 jetbot_motor_driver.py --ros-args -p wheel_separation:=0.12 -p max_output:=0.5

3) Nur Kommunikation testen, Motoren bleiben aus
       python3 jetbot_motor_driver.py --ros-args -p backend:=dry

Parameter (Float-Werte IMMER mit Punkt angeben, z. B. 1.0 statt 1):
  backend           auto | jetbot | direct | dry          (Standard: auto)
  i2c_bus           I2C-Bus des Motortreibers             (Standard: 1)
  i2c_address       Adresse des PCA9685, 96 = 0x60        (Standard: 96)
  wheel_separation  Spurweite b in m - gleicher Wert wie im URDF!
  max_wheel_speed   Radgeschwindigkeit in m/s bei voller PWM (kalibrieren)
  max_output        PWM-Obergrenze 0..1 (Sicherheit)      (Standard: 0.6)
  invert_left       linkes Rad dreht falsch herum         (Standard: false)
  invert_right      rechtes Rad dreht falsch herum        (Standard: false)
  swap_sides        links/rechts vertauscht               (Standard: false)
  cmd_timeout       Watchdog-Zeit in s                    (Standard: 0.5)
  topic             Topic-Name                            (Standard: cmd_vel)
  stamped           TwistStamped statt Twist erwarten     (Standard: false)
------------------------------------------------------------------------------
"""

import argparse
import atexit
import fcntl
import math
import os
import sys
import time


# =============================================================================
# Hardware-Schicht
# =============================================================================

class I2CDevice(object):
    """Minimaler I2C-Zugriff ueber den Linux-Treiber i2c-dev (ohne smbus)."""

    I2C_SLAVE = 0x0703  # ioctl-Nummer aus <linux/i2c-dev.h>

    def __init__(self, bus, address):
        path = '/dev/i2c-{}'.format(bus)
        self.fd = os.open(path, os.O_RDWR)
        fcntl.ioctl(self.fd, self.I2C_SLAVE, address)

    def write_reg(self, reg, value):
        os.write(self.fd, bytes([reg & 0xFF, value & 0xFF]))

    def read_reg(self, reg):
        os.write(self.fd, bytes([reg & 0xFF]))
        return os.read(self.fd, 1)[0]

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class PCA9685(object):
    """16-Kanal-PWM-Chip. Initialisierung wie in der Adafruit-MotorHAT-Bibliothek."""

    MODE1 = 0x00
    MODE2 = 0x01
    PRESCALE = 0xFE
    LED0_ON_L = 0x06
    ALL_LED_ON_L = 0xFA

    RESTART = 0x80
    SLEEP = 0x10
    ALLCALL = 0x01
    OUTDRV = 0x04

    def __init__(self, bus=1, address=0x60, freq=1600):
        self.dev = I2CDevice(bus, address)
        self.set_all(0, 0)
        self.dev.write_reg(self.MODE2, self.OUTDRV)
        self.dev.write_reg(self.MODE1, self.ALLCALL)
        time.sleep(0.005)
        mode1 = self.dev.read_reg(self.MODE1) & ~self.SLEEP  # aufwecken
        self.dev.write_reg(self.MODE1, mode1)
        time.sleep(0.005)
        self.set_freq(freq)

    def set_freq(self, freq):
        prescale = int(math.floor(25000000.0 / 4096.0 / float(freq) - 1.0 + 0.5))
        old = self.dev.read_reg(self.MODE1)
        self.dev.write_reg(self.MODE1, (old & 0x7F) | self.SLEEP)
        self.dev.write_reg(self.PRESCALE, prescale)
        self.dev.write_reg(self.MODE1, old)
        time.sleep(0.005)
        self.dev.write_reg(self.MODE1, old | self.RESTART)

    def set_pwm(self, channel, on, off):
        base = self.LED0_ON_L + 4 * channel
        self.dev.write_reg(base, on & 0xFF)
        self.dev.write_reg(base + 1, on >> 8)
        self.dev.write_reg(base + 2, off & 0xFF)
        self.dev.write_reg(base + 3, off >> 8)

    def set_all(self, on, off):
        self.dev.write_reg(self.ALL_LED_ON_L, on & 0xFF)
        self.dev.write_reg(self.ALL_LED_ON_L + 1, on >> 8)
        self.dev.write_reg(self.ALL_LED_ON_L + 2, off & 0xFF)
        self.dev.write_reg(self.ALL_LED_ON_L + 3, off >> 8)

    def set_pin(self, channel, high):
        if high:
            self.set_pwm(channel, 4096, 0)   # dauerhaft HIGH
        else:
            self.set_pwm(channel, 0, 4096)   # dauerhaft LOW

    def close(self):
        self.dev.close()


class DirectBackend(object):
    """PCA9685 + TB6612FNG direkt ansteuern (Kanalbelegung wie Adafruit MotorHAT,
    Motor 1 = links, Motor 2 = rechts - so wie die JetBot-Bibliothek)."""

    name = 'direct (PCA9685 + TB6612FNG ueber I2C)'

    # (PWM-Kanal, IN1-Kanal, IN2-Kanal)
    LEFT = (8, 10, 9)
    RIGHT = (13, 11, 12)

    def __init__(self, bus=1, address=0x60):
        self.pca = PCA9685(bus, address)

    def _drive(self, pins, value):
        pwm_ch, in1, in2 = pins
        duty = int(min(abs(value), 1.0) * 4095)
        if duty == 0:
            self.pca.set_pin(in1, False)
            self.pca.set_pin(in2, False)
            self.pca.set_pwm(pwm_ch, 0, 0)
            return
        # Richtungslogik wie in der JetBot-Bibliothek:
        # positiver Wert -> IN2 high (bei JetBot-Verdrahtung = vorwaerts)
        if value > 0:
            self.pca.set_pin(in1, False)
            self.pca.set_pin(in2, True)
        else:
            self.pca.set_pin(in2, False)
            self.pca.set_pin(in1, True)
        self.pca.set_pwm(pwm_ch, 0, duty)

    def set_motors(self, left, right):
        self._drive(self.LEFT, left)
        self._drive(self.RIGHT, right)

    def stop(self):
        self.set_motors(0.0, 0.0)

    def close(self):
        try:
            self.stop()
        finally:
            self.pca.close()


class JetbotLibBackend(object):
    """Nutzt die installierte jetbot-Bibliothek (z. B. die Waveshare-Version)."""

    name = 'jetbot-Bibliothek (Robot.set_motors)'

    def __init__(self):
        from jetbot import Robot  # noqa: E402 (nur wenn vorhanden)
        self.robot = Robot()

    def set_motors(self, left, right):
        self.robot.set_motors(left, right)

    def stop(self):
        self.robot.stop()

    def close(self):
        self.stop()


class DryBackend(object):
    """Keine Hardware - gibt nur aus, was an die Motoren ginge."""

    name = 'dry (keine Hardware, nur Ausgabe)'

    def __init__(self, log):
        self.log = log
        self._last = 0.0

    def set_motors(self, left, right):
        now = time.monotonic()
        if now - self._last > 0.5:
            self.log('[dry] links={:+.2f}  rechts={:+.2f}'.format(left, right))
            self._last = now

    def stop(self):
        pass

    def close(self):
        pass


def make_backend(kind, bus, address, log):
    """Waehlt das Backend. 'auto' = erst jetbot-Bibliothek, sonst direkt."""
    kind = (kind or 'auto').lower()
    if kind == 'dry':
        return DryBackend(log)
    if kind in ('auto', 'jetbot'):
        try:
            return JetbotLibBackend()
        except Exception as e:  # noqa: BLE001 - Import oder I2C kann scheitern
            if kind == 'jetbot':
                raise
            log('jetbot-Bibliothek nicht nutzbar ({}: {}) -> direkter I2C-Zugriff'
                .format(type(e).__name__, e))
    if kind in ('auto', 'direct'):
        try:
            return DirectBackend(bus, address)
        except OSError as e:
            raise RuntimeError(
                'Motortreiber auf /dev/i2c-{} Adresse 0x{:02X} nicht erreichbar ({}).\n'
                '  -> pruefen mit: sudo i2cdetect -y -r {}\n'
                '  -> Rechte: sudo usermod -aG i2c $USER  (danach neu einloggen)'
                .format(bus, address, e, bus))
    raise ValueError("Unbekanntes backend '{}' (auto|jetbot|direct|dry)".format(kind))


def map_to_motors(u_left, u_right, invert_left, invert_right, swap_sides):
    """Korrekturen fuer Verdrahtung: Richtung umkehren und/oder Seiten tauschen."""
    if invert_left:
        u_left = -u_left
    if invert_right:
        u_right = -u_right
    if swap_sides:
        u_left, u_right = u_right, u_left
    return u_left, u_right


# =============================================================================
# Selbsttest ohne ROS
# =============================================================================

def run_selftest(argv):
    parser = argparse.ArgumentParser(description='JetBot-Motor-Selbsttest (ohne ROS)')
    parser.add_argument('--selftest', action='store_true')
    parser.add_argument('--backend', default='auto')
    parser.add_argument('--bus', type=int, default=1)
    parser.add_argument('--address', type=lambda s: int(s, 0), default=0x60)
    parser.add_argument('--speed', type=float, default=0.35)
    parser.add_argument('--invert-left', action='store_true')
    parser.add_argument('--invert-right', action='store_true')
    parser.add_argument('--swap', action='store_true')
    args = parser.parse_args(argv)

    print('=' * 60)
    print(' JetBot Motor-Selbsttest - RAEDER IN DIE LUFT!')
    print(' Start in 3 Sekunden ... (Abbruch mit Strg+C)')
    print('=' * 60)
    time.sleep(3.0)

    backend = make_backend(args.backend, args.bus, args.address, print)
    atexit.register(backend.stop)
    print('Backend: {}\n'.format(backend.name))

    s = args.speed
    steps = [
        ('Nur LINKES Rad vorwaerts', s, 0.0),
        ('Nur RECHTES Rad vorwaerts', 0.0, s),
        ('Beide vorwaerts', s, s),
        ('Beide rueckwaerts', -s, -s),
        ('Auf der Stelle nach LINKS drehen', -s, s),
    ]
    try:
        for text, left, right in steps:
            print('-> {:35s} (links={:+.2f}, rechts={:+.2f})'.format(text, left, right))
            l_out, r_out = map_to_motors(left, right, args.invert_left,
                                         args.invert_right, args.swap)
            backend.set_motors(l_out, r_out)
            time.sleep(1.5)
            backend.stop()
            time.sleep(0.8)
    except KeyboardInterrupt:
        print('\nAbgebrochen.')
    finally:
        backend.close()

    print('\nPasst etwas nicht?')
    print('  Falsches Rad bewegt sich    -> --swap          bzw. -p swap_sides:=true')
    print('  Linkes Rad falsch herum     -> --invert-left   bzw. -p invert_left:=true')
    print('  Rechtes Rad falsch herum    -> --invert-right  bzw. -p invert_right:=true')
    print('  Rad brummt nur, dreht nicht -> --speed 0.5 (Motoren brauchen Mindest-PWM)')
    return 0


# =============================================================================
# ROS2-Node (Foxy / Humble / Jazzy)
# =============================================================================

def run_ros_node():
    import rclpy
    from rclpy.node import Node
    from geometry_msgs.msg import Twist, TwistStamped

    try:  # gibt es erst ab Humble
        from rclpy.executors import ExternalShutdownException
    except ImportError:  # Foxy
        class ExternalShutdownException(Exception):
            pass

    class JetbotMotorDriver(Node):

        def __init__(self):
            super().__init__('jetbot_motor_driver')

            # declare_parameter(name, default) funktioniert in Foxy und Jazzy
            self.declare_parameter('backend', 'auto')
            self.declare_parameter('i2c_bus', 1)
            self.declare_parameter('i2c_address', 96)  # 0x60
            self.declare_parameter('wheel_separation', 0.12)
            self.declare_parameter('max_wheel_speed', 0.4)
            self.declare_parameter('max_output', 0.6)
            self.declare_parameter('invert_left', False)
            self.declare_parameter('invert_right', False)
            self.declare_parameter('swap_sides', False)
            self.declare_parameter('cmd_timeout', 0.5)
            self.declare_parameter('topic', 'cmd_vel')
            self.declare_parameter('stamped', False)

            g = lambda name: self.get_parameter(name).value  # noqa: E731
            self.wheel_sep = float(g('wheel_separation'))
            self.max_wheel_speed = float(g('max_wheel_speed'))
            self.max_output = max(0.0, min(1.0, float(g('max_output'))))
            self.invert_left = bool(g('invert_left'))
            self.invert_right = bool(g('invert_right'))
            self.swap_sides = bool(g('swap_sides'))
            self.cmd_timeout = float(g('cmd_timeout'))
            self.stamped = bool(g('stamped'))
            topic = str(g('topic'))

            if self.max_wheel_speed <= 0.0:
                raise ValueError('max_wheel_speed muss > 0 sein')

            self.backend = make_backend(str(g('backend')), int(g('i2c_bus')),
                                        int(g('i2c_address')), self.get_logger().info)
            atexit.register(self.backend.stop)

            msg_type = TwistStamped if self.stamped else Twist
            self.create_subscription(msg_type, topic, self.on_cmd, 10)
            self.create_timer(0.05, self.watchdog)  # 20 Hz

            self.last_cmd_time = 0.0
            self.motors_active = False
            self.got_first_cmd = False
            self._last_log = 0.0
            self._last_err = 0.0

            self.get_logger().info(
                'Bereit. Backend: {} | Topic: /{} ({}) | b={:.3f} m, '
                'v_max={:.2f} m/s, max_output={:.2f}, Watchdog={:.2f} s'.format(
                    self.backend.name, topic.lstrip('/'), msg_type.__name__,
                    self.wheel_sep, self.max_wheel_speed, self.max_output,
                    self.cmd_timeout))

        # ---------------------------------------------------------------
        def on_cmd(self, msg):
            twist = msg.twist if self.stamped else msg
            v = float(twist.linear.x)     # m/s vorwaerts
            w = float(twist.angular.z)    # rad/s, positiv = links drehen

            # Differentialantrieb: v_l = v - w*b/2,  v_r = v + w*b/2
            v_l = v - w * self.wheel_sep / 2.0
            v_r = v + w * self.wheel_sep / 2.0

            # Normieren auf PWM-Bereich
            u_l = v_l / self.max_wheel_speed
            u_r = v_r / self.max_wheel_speed

            # Begrenzen, ohne das Verhaeltnis (= Kurvenradius) zu veraendern
            peak = max(abs(u_l), abs(u_r))
            if peak > self.max_output and peak > 0.0:
                scale = self.max_output / peak
                u_l *= scale
                u_r *= scale

            self.last_cmd_time = time.monotonic()
            if not self.got_first_cmd:
                self.got_first_cmd = True
                self.get_logger().info('Erstes cmd_vel empfangen - Verbindung steht!')

            self.apply(u_l, u_r)
            self.motors_active = (u_l != 0.0 or u_r != 0.0)

            now = time.monotonic()
            if now - self._last_log > 1.0:
                self.get_logger().info(
                    'v={:+.2f} m/s  w={:+.2f} rad/s  ->  links={:+.2f}  rechts={:+.2f}'
                    .format(v, w, u_l, u_r))
                self._last_log = now

        def apply(self, u_l, u_r):
            l_out, r_out = map_to_motors(u_l, u_r, self.invert_left,
                                         self.invert_right, self.swap_sides)
            try:
                self.backend.set_motors(l_out, r_out)
            except Exception as e:  # noqa: BLE001
                now = time.monotonic()
                if now - self._last_err > 2.0:
                    self.get_logger().error('Motor-Fehler: {}'.format(e))
                    self._last_err = now

        def watchdog(self):
            if self.motors_active and \
                    time.monotonic() - self.last_cmd_time > self.cmd_timeout:
                self.apply(0.0, 0.0)
                self.motors_active = False
                self.get_logger().info('Watchdog: kein cmd_vel mehr -> Motoren gestoppt')

        def shutdown_motors(self):
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001
                pass

    rclpy.init(args=sys.argv)
    node = None
    try:
        node = JetbotMotorDriver()
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.shutdown_motors()
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


def main():
    if '--selftest' in sys.argv[1:]:
        return run_selftest(sys.argv[1:])
    return run_ros_node()


if __name__ == '__main__':
    sys.exit(main())
